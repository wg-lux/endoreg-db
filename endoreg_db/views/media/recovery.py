"""Authenticated, center-scoped media recovery control plane."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar, cast
from uuid import UUID

from django.contrib.auth.models import User
from pydantic import BaseModel, ValidationError
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.schemas.openapi import AutoSchema

from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.media.recovery import runs
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryApplyRequest,
    MediaRecoveryDecisionsRequest,
    MediaRecoveryErrorResponse,
    MediaRecoveryRunDetail,
    MediaRecoveryRunListResponse,
    MediaRecoveryRunSummary,
    MediaRecoveryStartRequest,
)


ResponseModel = TypeVar("ResponseModel", bound=BaseModel)


def _respond(
    operation: Callable[[], ResponseModel],
    success: int = status.HTTP_200_OK,
) -> Response:
    try:
        payload = operation()
    except runs.MediaRecoveryConflict as exc:
        http = {
            "invalid_request": status.HTTP_400_BAD_REQUEST,
            "not_found": status.HTTP_404_NOT_FOUND,
            "access_revoked": status.HTTP_403_FORBIDDEN,
        }.get(exc.code, status.HTTP_409_CONFLICT)
        return Response(
            MediaRecoveryErrorResponse(code=exc.code).model_dump(mode="json"),
            status=http,
        )
    return Response(payload.model_dump(mode="json"), status=success)


def _parse_request(model: type[ResponseModel], payload: object) -> ResponseModel:
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise runs.MediaRecoveryConflict("invalid_request") from exc


class RecoverySchema(AutoSchema):
    """Reuse the shared Pydantic wire models as the OpenAPI source of truth."""

    def __init__(
        self,
        *,
        responses: dict[str, tuple[int, type[BaseModel]]],
        body: type[BaseModel] | None = None,
    ) -> None:
        super().__init__()
        self.responses = responses
        self.body = body

    @staticmethod
    def _content(model: type[BaseModel]) -> dict[str, object]:
        return {
            "application/json": {
                "schema": {"$ref": f"#/components/schemas/{model.__name__}"}
            }
        }

    def get_components(self, path: str, method: str) -> dict[str, object]:
        response = self.responses.get(method.upper())
        if response is None:
            return {}
        models: list[type[BaseModel]] = [response[1], MediaRecoveryErrorResponse]
        if self.body is not None and method.upper() == "POST":
            models.append(self.body)
        components: dict[str, object] = {}
        for model in models:
            schema = model.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )
            definitions = cast(dict[str, object], schema.pop("$defs", {}))
            components.update(definitions)
            components[model.__name__] = schema
        return components

    def get_request_body(self, path: str, method: str) -> dict[str, object]:
        if method.upper() != "POST" or self.body is None:
            return {}
        return {"required": True, "content": self._content(self.body)}

    def get_responses(self, path: str, method: str) -> dict[str, object]:
        configured = self.responses.get(method.upper())
        if configured is None:
            return super().get_responses(path, method)
        code, model = configured
        return {
            str(code): {"description": "", "content": self._content(model)},
            "400": {
                "description": "Invalid request",
                "content": self._content(MediaRecoveryErrorResponse),
            },
            "403": {
                "description": "Center or maintenance access denied",
                "content": self._content(MediaRecoveryErrorResponse),
            },
            "404": {
                "description": "Resource not found",
                "content": self._content(MediaRecoveryErrorResponse),
            },
            "409": {
                "description": "Recovery state, version or digest conflict",
                "content": self._content(MediaRecoveryErrorResponse),
            },
        }


class RecoveryView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, PolicyPermission]


class RecoveryRunListView(RecoveryView):
    schema = RecoverySchema(
        responses={
            "GET": (200, MediaRecoveryRunListResponse),
            "POST": (202, MediaRecoveryRunSummary),
        },
        body=MediaRecoveryStartRequest,
    )

    def get(self, request: Request) -> Response:
        actor = cast(User, request.user)
        return _respond(
            lambda: MediaRecoveryRunListResponse(runs=runs.list_runs(actor))
        )

    def post(self, request: Request) -> Response:
        actor = cast(User, request.user)
        return _respond(
            lambda: runs.summary(
                runs.start_run(
                    _parse_request(MediaRecoveryStartRequest, request.data), actor
                )
            ),
            status.HTTP_202_ACCEPTED,
        )


class RecoveryRunDetailView(RecoveryView):
    schema = RecoverySchema(responses={"GET": (200, MediaRecoveryRunDetail)})

    def get(self, request: Request, run_id: UUID) -> Response:
        return _respond(lambda: runs.run_detail(run_id, cast(User, request.user)))


class RecoveryRunDecisionsView(RecoveryView):
    schema = RecoverySchema(
        responses={"POST": (200, MediaRecoveryRunSummary)},
        body=MediaRecoveryDecisionsRequest,
    )

    def post(self, request: Request, run_id: UUID) -> Response:
        actor = cast(User, request.user)
        return _respond(
            lambda: runs.summary(
                runs.choose_actions(
                    run_id,
                    _parse_request(MediaRecoveryDecisionsRequest, request.data),
                    actor,
                )
            )
        )


class RecoveryRunApplyView(RecoveryView):
    schema = RecoverySchema(
        responses={"POST": (202, MediaRecoveryRunSummary)},
        body=MediaRecoveryApplyRequest,
    )

    def post(self, request: Request, run_id: UUID) -> Response:
        actor = cast(User, request.user)
        return _respond(
            lambda: runs.summary(
                runs.queue_apply(
                    run_id,
                    _parse_request(MediaRecoveryApplyRequest, request.data),
                    actor,
                )
            ),
            status.HTTP_202_ACCEPTED,
        )


class RecoveryRunCancelView(RecoveryView):
    schema = RecoverySchema(responses={"POST": (200, MediaRecoveryRunSummary)})

    def post(self, request: Request, run_id: UUID) -> Response:
        return _respond(
            lambda: runs.summary(runs.cancel_run(run_id, cast(User, request.user)))
        )
