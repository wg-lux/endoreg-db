"""Path-free, center-scoped recovery quarantine inventory and manual purge."""

from __future__ import annotations

from typing import cast

from django.contrib.auth.models import User
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryQuarantinePurgeRequest,
)
from pydantic import ValidationError
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.schemas.openapi import AutoSchema

from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.media.recovery.quarantine import (
    list_recovery_quarantine,
    purge_recovery_quarantine,
)


class RecoveryQuarantineItemSerializer(serializers.Serializer[dict[str, object]]):
    id = serializers.UUIDField()
    video_id = serializers.IntegerField(allow_null=True)
    finding = serializers.ChoiceField(choices=["inventory_orphan_transient"])
    size_bytes = serializers.IntegerField(min_value=0)
    quarantined_at = serializers.DateTimeField()
    actor_id = serializers.IntegerField(allow_null=True)


class RecoveryQuarantineListSerializer(serializers.Serializer[dict[str, object]]):
    items = RecoveryQuarantineItemSerializer(many=True)
    total_count = serializers.IntegerField(min_value=0)


class RecoveryQuarantinePurgeRequestSerializer(
    serializers.Serializer[dict[str, object]]
):
    entry_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=50
    )


class RecoveryQuarantinePurgeBlockSerializer(serializers.Serializer[dict[str, object]]):
    item_id = serializers.UUIDField()
    code = serializers.ChoiceField(
        choices=["file_changed", "not_found", "storage_unavailable"]
    )


class RecoveryQuarantinePurgeResponseSerializer(
    serializers.Serializer[dict[str, object]]
):
    purged_ids = serializers.ListField(child=serializers.UUIDField())
    blocked = RecoveryQuarantinePurgeBlockSerializer(many=True)


class RecoveryQuarantinePurgeSchema(AutoSchema):
    def get_request_serializer(
        self, path: str, method: str
    ) -> RecoveryQuarantinePurgeRequestSerializer:
        return RecoveryQuarantinePurgeRequestSerializer()

    def get_response_serializer(
        self, path: str, method: str
    ) -> RecoveryQuarantinePurgeResponseSerializer:
        return RecoveryQuarantinePurgeResponseSerializer()


def _invalid_request() -> Response:
    return Response({"code": "invalid_request"}, status=status.HTTP_400_BAD_REQUEST)


class RecoveryQuarantineListView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, PolicyPermission]
    serializer_class = RecoveryQuarantineListSerializer

    def get(self, request: Request) -> Response:
        try:
            limit = int(request.query_params.get("limit", 100))
            offset = int(request.query_params.get("offset", 0))
        except ValueError:
            return _invalid_request()
        if not (1 <= limit <= 500 and 0 <= offset < 2**31):
            return _invalid_request()
        result = list_recovery_quarantine(
            cast(User, request.user), limit=limit, offset=offset
        )
        return Response(result.model_dump(mode="json"))


class RecoveryQuarantinePurgeView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, PolicyPermission]
    serializer_class = RecoveryQuarantinePurgeResponseSerializer
    schema = RecoveryQuarantinePurgeSchema()

    def post(self, request: Request) -> Response:
        try:
            payload = MediaRecoveryQuarantinePurgeRequest.model_validate(request.data)
        except ValidationError:
            return _invalid_request()
        result = purge_recovery_quarantine(
            payload.entry_ids, actor=cast(User, request.user)
        )
        return Response(result.model_dump(mode="json"))
