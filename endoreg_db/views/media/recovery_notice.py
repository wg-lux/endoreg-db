"""Local recovery labels and audited overview notice dismissal."""

from __future__ import annotations

from typing import cast

from django.contrib.auth.models import User
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiResponse
from lx_dtypes.models.contracts.media_recovery import RecoveryDisplayLabelPayload
from rest_framework import serializers, status
from rest_framework.decorators import permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.openapi import api_view, operation_schema
from endoreg_db.services.centers.access import resolve_allowed_center_ids
from endoreg_db.services.hub.deployment import (
    hub_mode_enabled,
    local_study_server_mode_enabled,
)
from endoreg_db.services.media.recovery.video_actions import (
    dismiss_hub_reimport_notice,
    dismiss_raw_reimport_notice,
)
from endoreg_db.services.media.recovery.video_actions import (
    local_basename as _local_basename,
)
from endoreg_db.views.media.recovery import recovery_schema


def _assert_recovery_center(user: User, video: VideoFile) -> None:
    allowed = resolve_allowed_center_ids(user)
    if allowed is not None and video.center_id not in allowed:
        raise Http404("Video not found")


class RecoveryNoticeDismissSerializer(serializers.Serializer[dict[str, str]]):
    kind = serializers.ChoiceField(
        choices=("hub_reimport", "raw_reimport"), default="hub_reimport"
    )


@operation_schema(
    request=RecoveryNoticeDismissSerializer,
    responses={
        204: OpenApiResponse(description="Recovery notice dismissed for this reviewer")
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated, PolicyPermission])
@transaction.atomic
def dismiss_recovery_notice(request: Request, video_id: int) -> Response:
    video = get_object_or_404(VideoFile.objects.select_for_update(), pk=video_id)
    user = cast(User, request.user)
    _assert_recovery_center(user, video)
    payload = RecoveryNoticeDismissSerializer(data=request.data)
    payload.is_valid(raise_exception=True)
    if payload.validated_data["kind"] == "raw_reimport":
        dismiss_raw_reimport_notice(video, user)
    else:
        dismiss_hub_reimport_notice(video, user)
    return Response(status=status.HTTP_204_NO_CONTENT)


@recovery_schema(status_code=200, response=RecoveryDisplayLabelPayload)
@api_view(["GET"])
@permission_classes([IsAuthenticated, PolicyPermission])
def recovery_display_label(request: Request, video_id: int) -> Response:
    """Read an original basename only inside the local maintainer boundary."""
    if hub_mode_enabled() or local_study_server_mode_enabled():
        raise Http404
    video = get_object_or_404(
        VideoFile.objects.only("id", "center", "original_file_name"), pk=video_id
    )
    _assert_recovery_center(cast(User, request.user), video)
    payload = RecoveryDisplayLabelPayload(
        original_filename=_local_basename(video.original_file_name)
    )
    return Response(
        payload.model_dump(mode="json"),
        headers={"Cache-Control": "private, no-store"},
    )
