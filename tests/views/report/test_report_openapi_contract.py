"""Report mutations publish their shared request and host response contracts."""

from __future__ import annotations

from collections.abc import Iterator
from typing import cast

import pytest

from endoreg_db.urls import ninja_api

_REF_PREFIX = "#/components/schemas/"


def _refs(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in cast(dict[object, object], node).items():
            if key == "$ref" and isinstance(value, str):
                yield value
            else:
                yield from _refs(value)
    elif isinstance(node, list):
        for item in cast(list[object], node):
            yield from _refs(item)


@pytest.mark.parametrize(
    ("suffix", "request_model", "response_model", "statuses"),
    [
        (
            "/save-submission",
            "PatientExaminationReportSubmissionPayload",
            "PatientExaminationReportSubmissionResponseSchema",
            (200, 201),
        ),
        (
            "/make-report",
            "PatientExaminationReportMakeReportPayload",
            "PatientExaminationReportMakeReportResponseSchema",
            (200,),
        ),
    ],
)
def test_report_mutation_declares_request_and_response(
    suffix: str, request_model: str, response_model: str, statuses: tuple[int, ...]
) -> None:
    schema = ninja_api.get_openapi_schema(path_prefix="")
    paths = cast(dict[str, dict[str, dict[str, object]]], schema["paths"])
    (operation,) = [
        item["post"] for path, item in paths.items() if path.endswith(suffix)
    ]

    body = cast(dict[str, object], operation["requestBody"])
    content = cast(dict[str, dict[str, object]], body["content"])
    assert body["required"] is True
    assert content["application/json"]["schema"] == {
        "$ref": _REF_PREFIX + request_model
    }
    responses = cast(dict[int, dict[str, object]], operation["responses"])
    for status in statuses:
        content = cast(dict[str, dict[str, object]], responses[status]["content"])
        assert content["application/json"]["schema"] == {
            "$ref": _REF_PREFIX + response_model
        }


def test_every_component_reference_resolves() -> None:
    schema = ninja_api.get_openapi_schema(path_prefix="")
    components = cast(dict[str, object], schema["components"]["schemas"])

    dangling = {
        ref
        for ref in _refs(schema)
        if ref.startswith(_REF_PREFIX) and ref[len(_REF_PREFIX) :] not in components
    }

    assert dangling == set()
