from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast
from collections.abc import Iterable, Mapping

import yaml

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.data import TABULAR_IMPORT_TEMPLATES_FILE


def _normalize_header(value: str) -> str:
    return str(value).strip().casefold()


def _encode_normalized_headers(headers: Iterable[str]) -> list[bytes]:
    # Keep Python string equality for every header, including unpaired surrogates.
    return [header.encode("utf-8", errors="surrogatepass") for header in headers]


def normalize_patient_gender(value: object) -> str | None:
    return native.normalize_tabular_patient_gender(value)


def _yaml_mapping(value: object, *, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a mapping")
    rows = cast(dict[object, object], value)
    if not all(isinstance(key, str) for key in rows):
        raise ValueError(f"{field_name} keys must be strings")
    return cast(Mapping[str, object], rows)


def _yaml_mapping_sequence(
    value: object, *, field_name: str
) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    rows = cast(list[object], value)
    return tuple(
        _yaml_mapping(item, field_name=f"{field_name}[{index}]")
        for index, item in enumerate(rows)
    )


def _yaml_string_sequence(value: object, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    rows = cast(list[object], value)
    if not all(isinstance(item, str) for item in rows):
        raise ValueError(f"{field_name} entries must be strings")
    return tuple(cast(list[str], rows))


@dataclass(frozen=True, slots=True)
class ColumnTemplate:
    source_column: str
    target: str
    value_type: str


@dataclass(frozen=True, slots=True)
class DocumentTemplate:
    document_type: str
    description: str
    required_columns: tuple[str, ...]
    columns: tuple[ColumnTemplate, ...]

    @property
    def normalized_required_columns(self) -> tuple[str, ...]:
        return tuple(_normalize_header(column) for column in self.required_columns)

    @property
    def normalized_source_columns(self) -> tuple[str, ...]:
        return tuple(_normalize_header(column.source_column) for column in self.columns)


@dataclass(frozen=True, slots=True)
class TemplateMatch:
    template: DocumentTemplate
    matched_columns: tuple[str, ...]
    missing_required_columns: tuple[str, ...]
    unknown_columns: tuple[str, ...]


def _load_template_file(path: Path) -> list[DocumentTemplate]:
    loaded_payload: object = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    payload = _yaml_mapping(loaded_payload, field_name="tabular import template file")
    template_rows = _yaml_mapping_sequence(
        payload.get("templates") or [],
        field_name="templates",
    )
    templates: list[DocumentTemplate] = []

    for template_row in template_rows:
        columns = _yaml_mapping(template_row.get("columns") or {}, field_name="columns")
        column_specs = tuple(
            ColumnTemplate(
                source_column=source_column,
                target=str(spec["target"]),
                value_type=str(spec.get("type", "str")),
            )
            for source_column, spec in (
                (
                    source_column,
                    _yaml_mapping(spec, field_name=f"columns.{source_column}"),
                )
                for source_column, spec in columns.items()
            )
        )
        templates.append(
            DocumentTemplate(
                document_type=str(template_row["document_type"]),
                description=str(template_row.get("description", "")),
                required_columns=_yaml_string_sequence(
                    template_row.get("required_columns"),
                    field_name=f"{template_row['document_type']}.required_columns",
                ),
                columns=column_specs,
            )
        )
    return templates


@lru_cache(maxsize=1)
def load_document_templates() -> tuple[DocumentTemplate, ...]:
    return tuple(_load_template_file(TABULAR_IMPORT_TEMPLATES_FILE))


def resolve_document_template(headers: list[str] | tuple[str, ...]) -> TemplateMatch:
    normalized_headers = {
        _normalize_header(header): str(header).strip() for header in headers
    }
    templates = load_document_templates()
    best_indices, recognized = native.rank_tabular_templates(
        _encode_normalized_headers(normalized_headers),
        [
            (
                _encode_normalized_headers(template.normalized_required_columns),
                _encode_normalized_headers(template.normalized_source_columns),
            )
            for template in templates
        ],
    )
    if not best_indices:
        raise ValueError(
            "No known tabular import template matches the provided headers"
        )
    if len(best_indices) > 1:
        template_names = ", ".join(
            templates[index].document_type for index in best_indices
        )
        raise ValueError(f"Ambiguous tabular import headers; matched: {template_names}")

    matched: list[str] = []
    unknown: list[str] = []
    for header, is_recognized in zip(
        normalized_headers.values(), recognized, strict=True
    ):
        (matched if is_recognized else unknown).append(header)
    return TemplateMatch(
        template=templates[best_indices[0]],
        matched_columns=tuple(sorted(matched)),
        missing_required_columns=(),
        unknown_columns=tuple(sorted(unknown)),
    )


def normalize_document_row(
    row: dict[str, Any],
    *,
    template_match: TemplateMatch | None = None,
) -> dict[str, Any]:
    template_match = template_match or resolve_document_template(tuple(row.keys()))
    row_keys = list(row)
    canonical_row, raw_columns, unknown_columns = native.project_tabular_row(
        row,
        row_keys,
        _encode_normalized_headers(_normalize_header(key) for key in row_keys),
        [
            (source, column.target, column.value_type)
            for source, column in zip(
                _encode_normalized_headers(
                    template_match.template.normalized_source_columns
                ),
                template_match.template.columns,
                strict=True,
            )
        ],
    )
    return {
        "document_type": template_match.template.document_type,
        "description": template_match.template.description,
        "canonical_row": canonical_row,
        "raw_columns": raw_columns,
        "unknown_columns": unknown_columns,
        "matched_columns": list(template_match.matched_columns),
    }


def build_preanonymized_payload(
    normalized_document: dict[str, Any],
    *,
    source_system: str,
    center_name: str | None = None,
    center_key: str | None = None,
) -> dict[str, Any]:
    return native.project_preanonymized_tabular_payload(
        normalized_document, source_system, center_name, center_key
    )


__all__ = [
    "ColumnTemplate",
    "DocumentTemplate",
    "TemplateMatch",
    "build_preanonymized_payload",
    "load_document_templates",
    "normalize_patient_gender",
    "normalize_document_row",
    "resolve_document_template",
]
