"""Bounded activation export decoding; summaries never become sampled curves."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from xml.etree.ElementTree import Element, ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from lx_dtypes.models.contracts.electrosurgical_activations import (
    MAX_ACTIVATION_CSV_BYTES,
    MAX_ACTIVATIONS,
    ElectrosurgicalActivationLog,
    parse_electrosurgical_activation_csv,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils.hashs import get_bytes_hash
from endoreg_db.schemas.electrosurgical_activation import ActivationSourceFormat

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_UNIX_EPOCH = datetime(1970, 1, 1)


class ActivationExportError(ValueError):
    """The complete export was rejected; no partial import is permitted."""


@dataclass(frozen=True, slots=True)
class ParsedActivationExport:
    source_format: ActivationSourceFormat
    source_sha256: str
    log: ElectrosurgicalActivationLog
    # Excel stores fractional days. Preserve numeric cell lexemes and round only
    # datetime conversion to Python's microsecond resolution, with an exact bound.
    timestamp_rounding_error_seconds: Decimal


def parse_activation_export(
    content: bytes, *, source_format: ActivationSourceFormat, source_timezone: str
) -> ParsedActivationExport:
    if not content or len(content) > MAX_ACTIVATION_CSV_BYTES:
        raise ActivationExportError("Activation export is empty or exceeds 16 MiB")
    match source_format:
        case ActivationSourceFormat.CSV:
            normalized, error = content, Decimal(0)
        case ActivationSourceFormat.XLSX:
            normalized, error = _xlsx_csv(content)
    log = parse_electrosurgical_activation_csv(
        normalized, source_timezone=source_timezone
    )
    return ParsedActivationExport(source_format, get_bytes_hash(content), log, error)


def _xml(archive: ZipFile, name: str) -> Element:
    return fromstring(archive.read(name))


def _check_archive(archive: ZipFile) -> str:
    try:
        return native.activation_workbook_worksheet(
            [(entry.filename, entry.file_size) for entry in archive.infolist()]
        )
    except ValueError as exc:
        raise ActivationExportError(str(exc)) from exc


def _cell_text(cell: Element, strings: list[str]) -> str:
    if cell.find(f"{_NS}f") is not None:
        raise ActivationExportError("Workbook formulas are not activation measurements")
    value = cell.findtext(f"{_NS}v", default="")
    match cell.get("t", "n"):
        case "s":
            index = int(value)
            if not 0 <= index < len(strings):
                raise ActivationExportError("Invalid shared-string index")
            return strings[index]
        case "inlineStr":
            return "".join(part.text or "" for part in cell.iter(f"{_NS}t"))
        case "n" | "d":
            return value
        case _:
            raise ActivationExportError("Unsupported activation cell type")


def _require_declared_sheet(
    archive: ZipFile, workbook: Element, sheet_name: str
) -> None:
    sheets = workbook.findall(f"{_NS}sheets/{_NS}sheet")
    if len(sheets) != 1:
        raise ActivationExportError("Activation export requires one declared worksheet")
    relationship_id = sheets[0].get(f"{{{_DOC_REL}}}id")
    relationships = _xml(archive, "xl/_rels/workbook.xml.rels").findall(
        f"{_REL_NS}Relationship"
    )
    matches = [item for item in relationships if item.get("Id") == relationship_id]
    if not relationship_id or len(matches) != 1:
        raise ActivationExportError("Worksheet relationship is missing or ambiguous")
    relationship = matches[0]
    target = relationship.get("Target", "")
    resolved = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
    if (
        relationship.get("TargetMode") == "External"
        or relationship.get("Type") != f"{_DOC_REL}/worksheet"
        or resolved != sheet_name
    ):
        raise ActivationExportError("Declared worksheet does not match the export")


def _excel_datetime(value: str, date_1904: bool) -> tuple[str, Decimal]:
    with localcontext() as context:
        context.prec = 50
        converted = native.resolve_activation_excel_timestamp(Decimal(value), date_1904)
        if converted is None:
            raise ActivationExportError("Excel timestamp is outside supported bounds")
    ticks, error = converted
    timestamp = _UNIX_EPOCH + timedelta(microseconds=ticks)
    return timestamp.isoformat(sep=" "), error


def _worksheet_csv(
    sheet: Element, strings: list[str], date_1904: bool
) -> tuple[bytes, Decimal]:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    maximum_error = Decimal(0)
    rows = sheet.findall(f"{_NS}sheetData/{_NS}row")
    if not 1 < len(rows) <= MAX_ACTIVATIONS + 1:
        raise ActivationExportError("Workbook row count is outside supported bounds")
    for index, row in enumerate(rows):
        try:
            coordinates = native.ActivationWorksheetRow(index + 1, row.get("r", ""))
        except ValueError as exc:
            raise ActivationExportError(str(exc)) from exc
        values = [""] * 10
        for cell in row.findall(f"{_NS}c"):
            try:
                column = coordinates.reserve_column(cell.get("r", ""))
            except ValueError as exc:
                raise ActivationExportError(str(exc)) from exc
            value = _cell_text(cell, strings)
            if index > 0 and column == 1 and cell.get("t", "n") == "n":
                value, error = _excel_datetime(value, date_1904)
                maximum_error = max(maximum_error, error)
            values[column] = value
        writer.writerow(values)
    return output.getvalue().encode("utf-8"), maximum_error


def _xlsx_csv(content: bytes) -> tuple[bytes, Decimal]:
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            sheet_name = _check_archive(archive)
            workbook = _xml(archive, "xl/workbook.xml")
            _require_declared_sheet(archive, workbook, sheet_name)
            properties = workbook.find(f"{_NS}workbookPr")
            date1904 = properties is not None and properties.get("date1904") in {
                "1",
                "true",
            }
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                strings = [
                    "".join(part.text or "" for part in item.iter(f"{_NS}t"))
                    for item in _xml(archive, "xl/sharedStrings.xml").findall(
                        f"{_NS}si"
                    )
                ]
            return _worksheet_csv(_xml(archive, sheet_name), strings, date1904)
    except ActivationExportError:
        raise
    except (
        BadZipFile,
        KeyError,
        ValueError,
        InvalidOperation,
        OverflowError,
        ParseError,
        DefusedXmlException,
    ) as exc:
        raise ActivationExportError("Invalid activation workbook") from exc
