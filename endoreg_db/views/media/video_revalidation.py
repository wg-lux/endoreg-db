"""Dedicated reviewer endpoint for videos with a committed erased identity."""

from __future__ import annotations

from typing import cast

from django.db import models
from django.shortcuts import get_object_or_404
from lx_dtypes.models.contracts.media_recovery import (
    VideoRevalidationRequest,
    VideoRevalidationResponse,
)
from pydantic import ValidationError
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.schemas.openapi import AutoSchema

from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.clinical_lifecycle.persistence import (
    WorkflowConcurrencyError,
    WorkflowStateDriftError,
)
from endoreg_db.services.clinical_lifecycle.state_machine import (
    ClinicalLifecycleInvariantError,
    ClinicalLifecycleTransitionError,
)
from endoreg_db.services.privacy.video_revalidation import (
    VideoRevalidationConflictError,
    revalidate_erased_video,
)
from endoreg_db.services.secret_rotation.identity import identity_rotation_transaction
from endoreg_db.views.access_control import assert_center_scope_allowed


class VideoIdentityReviewRequestSerializer(serializers.Serializer[dict[str, object]]):
    """OpenAPI representation; validation uses the shared contract."""

    no_more_names_confirmed = serializers.ChoiceField(choices=[True])
    validation_comment = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=4000
    )
    tags = serializers.ListField(
        required=False, child=serializers.CharField(max_length=100), max_length=32
    )
    examination_date = serializers.DateField(required=False, allow_null=True)


class VideoIdentityReviewResponseSerializer(serializers.Serializer[dict[str, object]]):
    status = serializers.ChoiceField(choices=["validated"])
    video_id = serializers.IntegerField(min_value=1)


class VideoIdentityReviewSchema(AutoSchema):
    def get_request_serializer(
        self, path: str, method: str
    ) -> VideoIdentityReviewRequestSerializer:
        return VideoIdentityReviewRequestSerializer()

    def get_response_serializer(
        self, path: str, method: str
    ) -> VideoIdentityReviewResponseSerializer:
        return VideoIdentityReviewResponseSerializer()


@identity_rotation_transaction
def _apply_review(request: Request, pk: int, command: VideoRevalidationRequest) -> None:
    video = get_object_or_404(VideoFile.objects.select_for_update(), pk=pk)
    assert_center_scope_allowed(request=request, obj=video)
    actor = cast(object, request.user)
    if not isinstance(actor, models.Model):
        raise PermissionDenied
    revalidate_erased_video(video=video, command=command, actor=actor)


class VideoIdentityRevalidationView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, PolicyPermission]
    serializer_class = VideoIdentityReviewResponseSerializer
    schema = VideoIdentityReviewSchema()

    def post(self, request: Request, pk: int) -> Response:
        try:
            command = VideoRevalidationRequest.model_validate(request.data)
        except ValidationError:
            return Response(
                {"error_code": "invalid_video_revalidation_request"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            _apply_review(request, pk, command)
        except VideoRevalidationConflictError as exc:
            code = exc.code
        except MediaOperationDeferred:
            code = "active_media_operation"
        except (
            WorkflowConcurrencyError,
            WorkflowStateDriftError,
            ClinicalLifecycleInvariantError,
            ClinicalLifecycleTransitionError,
        ):
            code = "erased_identity_revalidation_unavailable"
        else:
            body = VideoRevalidationResponse(video_id=pk)
            return Response(body.model_dump(mode="json"), status=status.HTTP_200_OK)
        return Response({"error_code": code}, status=status.HTTP_409_CONFLICT)
