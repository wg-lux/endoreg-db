"""Authenticated, center-scoped media recovery control plane."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar, cast
from uuid import UUID

from django.contrib.auth.models import User
from drf_spectacular.utils import OpenApiResponse
from pydantic import BaseModel, ValidationError
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.openapi import OpenApiAPIView, operation_schema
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
ViewHandler = TypeVar("ViewHandler", bound=Callable[..., Response])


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


_RECOVERY_ERROR_RESPONSES = {
    400: OpenApiResponse(MediaRecoveryErrorResponse, description="Invalid request"),
    403: OpenApiResponse(
        MediaRecoveryErrorResponse,
        description="Center or maintenance access denied",
    ),
    404: OpenApiResponse(MediaRecoveryErrorResponse, description="Resource not found"),
    409: OpenApiResponse(
        MediaRecoveryErrorResponse,
        description="Recovery state, version or digest conflict",
    ),
}


def recovery_schema(
    *,
    status_code: int,
    response: type[BaseModel],
    request: type[BaseModel] | None = None,
    operation_id: str | None = None,
) -> Callable[[ViewHandler], ViewHandler]:
    """Document a recovery operation with the shared Pydantic wire models."""
    return operation_schema(
        operation_id=operation_id,
        request=request,
        responses={status_code: response, **_RECOVERY_ERROR_RESPONSES},
    )


class RecoveryView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, PolicyPermission]


class RecoveryRunListView(RecoveryView):
    @recovery_schema(
        status_code=200,
        response=MediaRecoveryRunListResponse,
        operation_id="media_recovery_runs_list",
    )
    def get(self, request: Request) -> Response:
        actor = cast(User, request.user)
        return _respond(
            lambda: MediaRecoveryRunListResponse(runs=runs.list_runs(actor))
        )

    @recovery_schema(
        status_code=202,
        response=MediaRecoveryRunSummary,
        request=MediaRecoveryStartRequest,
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
    @recovery_schema(status_code=200, response=MediaRecoveryRunDetail)
    def get(self, request: Request, run_id: UUID) -> Response:
        return _respond(lambda: runs.run_detail(run_id, cast(User, request.user)))


class RecoveryRunDecisionsView(RecoveryView):
    @recovery_schema(
        status_code=200,
        response=MediaRecoveryRunSummary,
        request=MediaRecoveryDecisionsRequest,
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
    @recovery_schema(
        status_code=202,
        response=MediaRecoveryRunSummary,
        request=MediaRecoveryApplyRequest,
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
    @recovery_schema(status_code=200, response=MediaRecoveryRunSummary)
    def post(self, request: Request, run_id: UUID) -> Response:
        return _respond(
            lambda: runs.summary(runs.cancel_run(run_id, cast(User, request.user)))
        )
