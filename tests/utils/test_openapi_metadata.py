from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Protocol, cast

import pytest

from django.http import HttpRequest
from django.urls import URLPattern, URLResolver
from rest_framework.response import Response
from rest_framework.views import APIView

from endoreg_db.openapi import (
    OpenApiAPIView,
    OpenApiUnspecifiedObjectSerializer,
    api_view,
)
from endoreg_db.urls import urlpatterns


class _DecoratedApiView(Protocol):
    cls: type[OpenApiAPIView]


def test_class_based_views_receive_the_standard_openapi_serializer() -> None:
    assert OpenApiAPIView.serializer_class is OpenApiUnspecifiedObjectSerializer


def test_function_based_views_receive_the_standard_openapi_serializer() -> None:
    @api_view(["GET"])
    def endpoint(request: HttpRequest) -> Response:
        del request
        return Response({})

    decorated_endpoint = cast(_DecoratedApiView, endpoint)
    assert decorated_endpoint.cls.serializer_class is OpenApiUnspecifiedObjectSerializer


def _flatten_urlpatterns(
    patterns: list[URLPattern | URLResolver],
) -> list[URLPattern]:
    flattened: list[URLPattern] = []
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            flattened.extend(_flatten_urlpatterns(list(pattern.url_patterns)))
        else:
            flattened.append(pattern)
    return flattened


def test_every_url_mounted_drf_view_exposes_serializer_metadata() -> None:
    documented_view_count = 0
    for pattern in _flatten_urlpatterns(urlpatterns):
        callback = pattern.callback
        view_class = getattr(callback, "cls", None) or getattr(
            callback, "view_class", None
        )
        if not isinstance(view_class, type) or not issubclass(view_class, APIView):
            continue
        if not view_class.__module__.startswith("endoreg_db."):
            continue
        documented_view_count += 1
        assert hasattr(view_class, "serializer_class"), str(pattern.pattern)

    assert documented_view_count > 0


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

# Mirrors lx-annotate's export_openapi command. It runs in a fresh process
# because extend_schema binds to DEFAULT_SCHEMA_CLASS when views are imported.
_SPECTACULAR_SCHEMA_SCRIPT = """
import json
import sys

import django

django.setup()

from drf_spectacular.generators import SchemaGenerator

from endoreg_db.urls import urlpatterns

schema = SchemaGenerator(patterns=urlpatterns).get_schema(request=None, public=True)
with open(sys.argv[1], "w", encoding="utf-8") as output:
    json.dump(schema, output)
"""

type JsonObject = dict[str, object]


@pytest.fixture(scope="module")
def spectacular_schema(tmp_path_factory: pytest.TempPathFactory) -> JsonObject:
    output = tmp_path_factory.mktemp("openapi") / "endoreg-drf.json"
    result = subprocess.run(
        [sys.executable, "-c", _SPECTACULAR_SCHEMA_SCRIPT, str(output)],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.openapi_schema_settings"},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    return cast(JsonObject, json.loads(output.read_text(encoding="utf-8")))


def _operation(schema: JsonObject, path: str, method: str) -> JsonObject:
    paths = cast(dict[str, dict[str, JsonObject]], schema["paths"])
    return paths[path][method]


def _json_ref(container: object) -> object:
    content = cast(dict[str, dict[str, JsonObject]], container)["content"]
    return cast(JsonObject, content["application/json"]["schema"]).get("$ref")


def _response_ref(operation: JsonObject, status_code: str) -> object:
    return _json_ref(cast(dict[str, object], operation["responses"])[status_code])


def _component(name: str) -> str:
    return f"#/components/schemas/{name}"


def test_drf_spectacular_documents_recovery_contracts(
    spectacular_schema: JsonObject,
) -> None:
    run_list = "/media/recovery/runs/"
    start = _operation(spectacular_schema, run_list, "post")
    assert _json_ref(start["requestBody"]) == _component("MediaRecoveryStartRequest")
    assert _response_ref(start, "202") == _component("MediaRecoveryRunSummary")
    for status_code in ("400", "403", "404", "409"):
        assert _response_ref(start, status_code) == _component(
            "MediaRecoveryErrorResponse"
        )
    listing = _operation(spectacular_schema, run_list, "get")
    assert listing["operationId"] == "media_recovery_runs_list"
    assert "requestBody" not in listing
    assert _response_ref(listing, "200") == _component("MediaRecoveryRunListResponse")

    apply = _operation(
        spectacular_schema, "/media/recovery/runs/{run_id}/apply/", "post"
    )
    assert _json_ref(apply["requestBody"]) == _component("MediaRecoveryApplyRequest")
    assert _response_ref(apply, "202") == _component("MediaRecoveryRunSummary")

    label = _operation(
        spectacular_schema,
        "/media/videos/{video_id}/recovery-display-label/",
        "get",
    )
    assert _response_ref(label, "200") == _component("RecoveryDisplayLabelPayload")

    dismiss = _operation(
        spectacular_schema,
        "/media/videos/{video_id}/recovery-notice/dismiss/",
        "post",
    )
    dismiss_body = cast(JsonObject, dismiss["requestBody"])
    assert dismiss_body.get("required", False) is False
    assert _json_ref(dismiss_body) == _component("RecoveryNoticeDismiss")
    assert set(cast(JsonObject, dismiss["responses"])) == {"204"}

    components = cast(JsonObject, spectacular_schema["components"])
    schemas = cast(JsonObject, components["schemas"])
    dismiss_schema = cast(JsonObject, schemas["RecoveryNoticeDismiss"])
    assert "kind" not in cast(list[str], dismiss_schema.get("required", []))
    kind = cast(dict[str, JsonObject], dismiss_schema["properties"])["kind"]
    assert kind["default"] == "hub_reimport"
    assert kind["allOf"] == [{"$ref": _component("RecoveryNoticeDismissKindEnum")}]
    assert cast(JsonObject, schemas["RecoveryNoticeDismissKindEnum"])["enum"] == [
        "hub_reimport",
        "raw_reimport",
    ]
    assert {
        "MediaRecoveryRunSummary",
        "MediaRecoveryErrorResponse",
        "MediaRecoveryStartRequest",
    } <= schemas.keys()


def test_drf_spectacular_documents_serializer_backed_recovery_contracts(
    spectacular_schema: JsonObject,
) -> None:
    purge = _operation(spectacular_schema, "/media/storage/quarantine/purge/", "post")
    assert _json_ref(purge["requestBody"]) == _component(
        "RecoveryQuarantinePurgeRequest"
    )
    assert _response_ref(purge, "200") == _component("RecoveryQuarantinePurgeResponse")

    revalidation = _operation(
        spectacular_schema, "/media/videos/{id}/revalidation/", "post"
    )
    assert _json_ref(revalidation["requestBody"]) == _component(
        "VideoIdentityReviewRequest"
    )
    assert _response_ref(revalidation, "200") == _component(
        "VideoIdentityReviewResponse"
    )
