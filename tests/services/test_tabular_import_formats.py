from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from endoreg_db.services.imports import tabular_import_formats
from endoreg_db.services.imports.tabular_import_formats import (
    ColumnTemplate,
    DocumentTemplate,
    TemplateMatch,
    build_preanonymized_payload,
    load_document_templates,
    normalize_document_row,
    normalize_patient_gender,
    resolve_document_template,
)


def test_load_document_templates_includes_configured_formats() -> None:
    templates = load_document_templates()

    assert any(template.document_type == "cwd" for template in templates)
    assert any(template.document_type == "radiologie" for template in templates)
    assert any(template.document_type == "meona_medikamente" for template in templates)


def test_resolve_document_template_matches_cwd_headers() -> None:
    match = resolve_document_template(
        (
            "PatientNr",
            "FallNr",
            "Dokumentzeit",
            "Dokumentnummer",
            "Dokumentversion",
            "pmdAnam",
        )
    )

    assert match.template.document_type == "cwd"
    assert match.unknown_columns == ()


def test_template_ranking_requires_all_headers_and_reports_best_ties_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = ColumnTemplate("Identity", "identity", "str")
    name = ColumnTemplate("Straße", "name", "str")
    extra = ColumnTemplate("Extra", "extra", "str")
    templates = (
        DocumentTemplate("ineligible", "", ("missing",), (identity, name, extra)),
        DocumentTemplate("lower_score", "", ("identity",), (identity,)),
        DocumentTemplate("second", "", ("identity",), (identity, name)),
        DocumentTemplate("first", "", ("identity",), (identity, extra)),
    )
    monkeypatch.setattr(
        tabular_import_formats, "load_document_templates", lambda: templates
    )

    match = resolve_document_template(
        [" Extra unknown ", "straße", "IDENTITY", " STRASSE "]
    )
    assert match.template.document_type == "second"
    assert match.matched_columns == ("IDENTITY", "STRASSE")
    assert match.unknown_columns == ("Extra unknown",)
    assert match.missing_required_columns == ()

    with pytest.raises(
        ValueError, match=r"^Ambiguous tabular import headers; matched: second, first$"
    ):
        resolve_document_template(["Identity", "Straße", "Extra"])
    with pytest.raises(
        ValueError,
        match=r"^No known tabular import template matches the provided headers$",
    ):
        resolve_document_template(["Extra"])


def test_row_projection_preserves_duplicate_header_precedence_and_unknown_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template = DocumentTemplate(
        "sample",
        "",
        ("STRASSE",),
        (
            ColumnTemplate("Straße", "value", "int"),
            ColumnTemplate("unavailable", "absent", "str"),
        ),
    )
    monkeypatch.setattr(
        tabular_import_formats, "load_document_templates", lambda: (template,)
    )
    row = {"Straße": "1", " STRASSE ": "2", "extra\ud800": 7, "EXTRA\ud800": 8}

    assert normalize_document_row(row) == {
        "document_type": "sample",
        "description": "",
        "canonical_row": {"value": 2},
        "raw_columns": {" STRASSE ": "2"},
        "unknown_columns": {"extra\ud800": 7, "EXTRA\ud800": 8},
        "matched_columns": ["STRASSE"],
    }


def _scalar_template(value_type: str) -> TemplateMatch:
    template = DocumentTemplate(
        "sample",
        "",
        ("cell",),
        (ColumnTemplate("cell", "value", value_type),),
    )
    return TemplateMatch(template, ("cell",), (), ())


@pytest.mark.parametrize(
    ("value_type", "value", "expected"),
    [
        ("str", "\x1c \ud800 \x1c", "\ud800"),
        ("str", " \t", None),
        ("int", " +١_٢ ", 12),
        ("int", "1.5", None),
        ("int", True, 1),
        ("int", -2.9, -2),
        ("int", 2**100, 2**100),
        ("bool", " Ja ", True),
        ("bool", " NEIN ", False),
        ("bool", "\ud800", None),
        ("bool", -0.0, False),
        ("bool", float("nan"), True),
        ("datetime", "2024-02-29T1:02:03.4", datetime(2024, 2, 29, 1, 2, 3, 400000)),
        ("datetime", "29.02.2024 1:02", datetime(2024, 2, 29, 1, 2)),
        ("datetime", "29.02.2023", None),
        ("datetime", date(2024, 2, 29), datetime(2024, 2, 29)),
        (
            "datetime",
            datetime(2024, 2, 29, tzinfo=timezone.utc),
            datetime(2024, 2, 29, tzinfo=timezone.utc),
        ),
        ("custom", " preserve whitespace ", " preserve whitespace "),
    ],
)
def test_native_row_scalar_conversion_preserves_import_contract(
    value_type: str, value: object, expected: object
) -> None:
    normalized = normalize_document_row(
        {"cell": value}, template_match=_scalar_template(value_type)
    )
    actual = normalized["canonical_row"]["value"]

    assert actual == expected
    assert type(actual) is type(expected)
    assert normalized["raw_columns"]["cell"] is value
    if isinstance(value, datetime):
        assert actual is value


@pytest.mark.parametrize(
    ("value", "error"),
    [(float("nan"), ValueError), (float("inf"), OverflowError)],
)
def test_native_integer_coercion_propagates_nonfinite_float_errors(
    value: float, error: type[Exception]
) -> None:
    with pytest.raises(error):
        normalize_document_row({"cell": value}, template_match=_scalar_template("int"))


def test_normalize_document_row_builds_preanonymized_payload_for_cwd() -> None:
    normalized = normalize_document_row(
        {
            "PatientNr": "2000007988",
            "FallNr": "0016361635",
            "Dokumentzeit": "2024-10-14 10:10:00.000",
            "Dokumentnummer": "0000000000000010076929212",
            "Dokumentversion": "3",
            "pmdAnam": "already anonymized summary",
        }
    )

    payload = build_preanonymized_payload(
        normalized,
        source_system="cwd_export",
        center_name="test-center",
    )

    assert normalized["document_type"] == "cwd"
    assert normalized["canonical_row"]["patient_nr"] == "2000007988"
    assert payload["external_id"] == "2000007988"
    assert payload["casenumber"] == "0016361635"
    assert payload["anonymized_text"] == "already anonymized summary"
    assert payload["examination_date"] == "2024-10-14"
    assert payload["examination_time"] == "10:10:00"
    assert payload["center_name"] == "test-center"
    assert payload["source_document_type"] == "cwd"


def test_preanonymized_payload_preserves_field_precedence_and_order() -> None:
    raw_columns = {"sample": "source"}
    preferred_time = datetime(2026, 1, 21, 12, 34, 56, 999999, tzinfo=timezone.utc)
    canonical: dict[str, object] = {
        "patient_nr": "",
        "source_patient_id": "sample-person",
        "fall_nr": "sample-case",
        "pmd_anam": [],
        "str_text": "preferred summary",
        "befund": "later summary",
        "geschlecht": " W ",
        "dokumentnummer": "",
        "main_order_id": "preferred document",
        "medication_row_id": "later document",
        "dokumentversion": 0,
        "dokumentzeit": None,
        "date_erstellzeit": preferred_time,
        "zugangszeit": datetime(2026, 2, 1),
    }

    payload = build_preanonymized_payload(
        {
            # The existing boundary accepts dict-compatible row inputs.
            "canonical_row": tuple(canonical.items()),
            "document_type": "sample",
            "raw_columns": raw_columns,
        },
        source_system="sample_system",
        center_name="sample_center",
        center_key="sample_key",
    )

    assert list(payload.items()) == [
        ("external_id", "sample-person"),
        ("casenumber", "sample-case"),
        ("anonymized_text", "preferred summary"),
        ("patient_gender", "female"),
        ("source_system", "sample_system"),
        ("source_document_type", "sample"),
        ("original_document_id", "preferred document"),
        ("original_document_version", 0),
        ("raw_columns", raw_columns),
        ("external_id_origin", "sample_system"),
        ("center_name", "sample_center"),
        ("center_key", "sample_key"),
        ("examination_date", "2026-01-21"),
        ("examination_time", "12:34:56"),
    ]
    assert payload["raw_columns"] is raw_columns


@pytest.mark.parametrize("non_datetime", ["", False, date(2026, 2, 1)])
def test_preanonymized_payload_preserves_false_fallbacks_and_datetime_admission(
    non_datetime: object,
) -> None:
    custom_version = object()
    payload = build_preanonymized_payload(
        {
            "canonical_row": {
                "dokumentzeit": non_datetime,
                "date_erstellzeit": datetime(2026, 2, 1),
                "patient_nr": [],
                "source_patient_id": False,
                "fall_nr": {},
                "medication_row_id": 0,
                "dokumentversion": custom_version,
            },
            "document_type": "",
            "raw_columns": [],
        },
        source_system="sample_system",
        center_name="",
    )

    assert payload == {
        "external_id": False,
        "source_system": "sample_system",
        "original_document_id": 0,
        "original_document_version": custom_version,
    }
    assert payload["original_document_version"] is custom_version


def test_normalize_document_row_preserves_unknown_columns() -> None:
    normalized = normalize_document_row(
        {
            "PatientNr": "2000007988",
            "PatientAlter": "65",
            "Geschlecht": "female",
            "ExtraColumn": "surplus",
        }
    )

    assert normalized["document_type"] == "patienten"
    assert normalized["unknown_columns"] == {"ExtraColumn": "surplus"}


def test_normalize_patient_gender_maps_source_codes_to_contract_values() -> None:
    expected_values = {
        "M": "male",
        "männlich": "male",
        "W": "female",
        "weiblich": "female",
        "D": "other",
        "unbekannt": "unknown",
        "  \x1cMÄNNLICH ": "male",
        "\ud800": "\ud800",
    }

    assert {
        source_value: normalize_patient_gender(source_value)
        for source_value in expected_values
    } == expected_values
    assert normalize_patient_gender("unsupported") == "unsupported"
