"""Assign a human-authored tag to a shared finding definition."""

from typing import cast

from django.contrib.auth.models import User
from django.shortcuts import get_object_or_404
from pydantic import BaseModel
from rest_framework import serializers
from rest_framework.decorators import permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.models.medical.finding.finding import Finding, FindingTagAssignment
from endoreg_db.models.other.tag import Tag
from endoreg_db.openapi import api_view, operation_schema


class FindingTagInput(serializers.Serializer[dict[str, str]]):
    name = serializers.CharField(max_length=Tag.NAME_MAX_LENGTH)


class FindingTagOutput(BaseModel):
    name: str
    source: FindingTagAssignment.Source


@operation_schema(request=FindingTagInput, responses={200: FindingTagOutput})
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def assign_finding_tag(request: Request, finding_id: int) -> Response:
    actor = cast(User, request.user)
    if not actor.has_perm("endoreg_db.add_findingtagassignment"):
        raise PermissionDenied()
    payload = FindingTagInput(data=request.data)
    payload.is_valid(raise_exception=True)
    finding = get_object_or_404(Finding, pk=finding_id)
    assignment = FindingTagAssignment.assign(
        finding, payload.validated_data["name"], actor_id=actor.pk
    )
    return Response(
        FindingTagOutput(
            name=assignment.tag.name,
            source=FindingTagAssignment.Source(assignment.source),
        ).model_dump(mode="json")
    )
