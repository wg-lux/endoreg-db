"""OpenAPI request bodies for Django Ninja handlers that parse JSON themselves.

Some handlers read ``request.body`` directly to keep their error contract:
``400`` for malformed JSON, ``422`` with the Pydantic error list, the optional
``{"payload": ...}`` wrapper, and the difference between an omitted field and
an empty list (``model_fields_set``). Ninja documents only parameters it
validates itself, so those operations have no ``requestBody``.

:func:`json_body_openapi` documents the shared request model for such an
operation without changing how the request is parsed. :class:`DocumentedBodyNinjaAPI`
adds the referenced model and its definitions to the OpenAPI components.
"""

from __future__ import annotations

from typing import Any, cast

from ninja import NinjaAPI
from ninja.openapi.schema import REF_TEMPLATE, OpenAPISchema
from ninja.schema import NinjaGenerateJsonSchema
from pydantic import BaseModel

_JSON_BODY_MODELS: dict[str, type[BaseModel]] = {}


def json_body_openapi(model: type[BaseModel]) -> dict[str, Any]:
    """Return ``openapi_extra`` that documents ``model`` as the JSON request body.

    Ninja does not validate the documented body; the handler stays responsible
    for parsing it with ``model``.
    """
    name = model.__name__
    if _JSON_BODY_MODELS.setdefault(name, model) is not model:
        raise ValueError(
            f"OpenAPI component {name!r} is already bound to another model."
        )
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": REF_TEMPLATE.format(model=name)}
                }
            },
        }
    }


class DocumentedBodyNinjaAPI(NinjaAPI):
    """Ninja API that publishes the request models of :func:`json_body_openapi`."""

    def get_openapi_schema(
        self,
        *,
        path_prefix: str | None = None,
        path_params: dict[str, Any] | None = None,
    ) -> OpenAPISchema:
        schema = super().get_openapi_schema(
            path_prefix=path_prefix, path_params=path_params
        )
        components = cast(dict[str, object], schema["components"]["schemas"])
        for name, model in _JSON_BODY_MODELS.items():
            body = model.model_json_schema(
                ref_template=REF_TEMPLATE,
                schema_generator=NinjaGenerateJsonSchema,
                mode="validation",
            )
            definitions: dict[str, Any] = body.pop("$defs", {})
            for component, definition in {**definitions, name: body}.items():
                components.setdefault(component, definition)
        return schema


__all__ = ["DocumentedBodyNinjaAPI", "json_body_openapi"]
