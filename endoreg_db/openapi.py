"""DRF schema metadata conventions for Endoreg API endpoints."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TypeVar, cast

from django.http import HttpResponse, StreamingHttpResponse

# Upstream annotates parameters with unparameterised Serializer generics; the
# decorator's own signature, (F) -> F, is fully typed.
from drf_spectacular.utils import (
    extend_schema,  # pyright: ignore[reportUnknownVariableType]
)
from rest_framework import serializers
from rest_framework.decorators import api_view as drf_api_view
from rest_framework.views import APIView


class OpenApiUnspecifiedObjectSerializer(serializers.Serializer[dict[str, object]]):
    """Schema-only marker for a legacy JSON object whose fields are not declared yet.

    New endpoints must provide a concrete request and response serializer. This
    marker lets Django REST Framework endpoints that still validate their body
    manually remain visible in OpenAPI without claiming a field-level contract.
    """


class OpenApiAPIView(APIView):
    """Base class that supplies the mandatory fallback schema metadata."""

    serializer_class = OpenApiUnspecifiedObjectSerializer


ViewFunction = TypeVar(
    "ViewFunction", bound=Callable[..., HttpResponse | StreamingHttpResponse]
)


def api_view(http_method_names: list[str]) -> Callable[[ViewFunction], ViewFunction]:
    """Attach fallback serializer metadata to a function-based DRF endpoint."""

    def decorate(view: ViewFunction) -> ViewFunction:
        decorated = drf_api_view(http_method_names)(view)
        setattr(decorated.cls, "serializer_class", OpenApiUnspecifiedObjectSerializer)
        return cast(ViewFunction, decorated)

    return decorate


def operation_schema(
    *,
    request: object,
    responses: Mapping[int, object],
    operation_id: str | None = None,
) -> Callable[[ViewFunction], ViewFunction]:
    """Declare one operation's drf-spectacular request and response contract.

    Place it above ``api_view`` for function views, or on the handler method of
    an ``APIView``. ``request=None`` documents an operation without a body.
    Responses accept serializers, Pydantic models or ``OpenApiResponse``. Pass
    ``operation_id`` when a collection and its detail route would otherwise
    derive the same identifier.
    """
    return extend_schema(
        operation_id=operation_id, request=request, responses=dict(responses)
    )
