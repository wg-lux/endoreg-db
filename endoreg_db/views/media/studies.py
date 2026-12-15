"""Owner-scoped CRUD for persistent studies, without clinical record deletion."""

from typing import cast

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.shortcuts import get_object_or_404
from lx_dtypes.models.contracts.study import StudyDefinition
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.models.other.study import Study
from endoreg_db.openapi import OpenApiAPIView, operation_schema
from endoreg_db.services.studies.vocabulary import request_study_vocabulary
from endoreg_db.services.studies.vocabulary_sender import (
    PublicationReport,
    PublicationRequest,
    PublicationTargets,
    publication_peers,
    publish_vocabulary,
)
from endoreg_db.views.media.table_mappings import TableImportPermission


def study_response(study: Study) -> dict[str, object]:
    return {
        "id": study.pk,
        "uuid": str(study.uuid),
        "name": study.name,
        "hypothesis": study.hypothesis,
        "description": study.description,
        "created_by_id": study.created_by_id,
        "created_at": study.created_at.isoformat(),
        "updated_at": study.updated_at.isoformat(),
    }


class StudyVocabularyView(OpenApiAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        vocabulary = request_study_vocabulary(request)
        return Response(
            [
                {
                    "group": group,
                    "options": [option.model_dump(mode="json") for option in options],
                }
                for group, options in vocabulary.groups.items()
            ],
            headers={"Cache-Control": "private, no-store"},
        )


class PublicationAdministrator(BasePermission):
    def has_permission(self, request: Request, view: object) -> bool:
        return request.user.is_active and bool(
            getattr(request.user, "is_superuser", False)
        )


class StudyVocabularyPublicationView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, PublicationAdministrator]
    parser_classes = [JSONParser]

    @operation_schema(request=None, responses={200: PublicationTargets})
    def get(self, request: Request) -> Response:
        _, peers = publication_peers()
        targets = PublicationTargets(targets=[target for target, _ in peers.values()])
        return Response(
            targets.model_dump(), headers={"Cache-Control": "private, no-store"}
        )

    @operation_schema(request=PublicationRequest, responses={200: PublicationReport})
    def post(self, request: Request) -> Response:
        try:
            report = publish_vocabulary(
                cast(int, request.user.pk),
                PublicationRequest.model_validate(request.data),
            )
        except ValueError:
            return Response(
                {"detail": "Invalid publication or peer selection."}, status=400
            )
        except ImproperlyConfigured:
            return Response(
                {"detail": "Study publication configuration unavailable."}, status=503
            )
        return Response(
            report.model_dump(), headers={"Cache-Control": "private, no-store"}
        )


class StudiesView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, TableImportPermission]

    def get(self, request: Request) -> Response:
        return Response(
            [
                study_response(study)
                for study in Study.objects.filter(created_by_id=request.user.pk)
            ]
        )

    def post(self, request: Request) -> Response:
        try:
            definition = StudyDefinition.model_validate(request.data)
        except ValueError:
            return Response({"detail": "Invalid study definition"}, status=400)
        study = Study.objects.create(
            created_by_id=request.user.pk, **definition.model_dump()
        )
        return Response(study_response(study), status=201)


class StudyDetailView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, TableImportPermission]

    def get(self, request: Request, study_id: int) -> Response:
        return Response(
            study_response(
                get_object_or_404(Study, pk=study_id, created_by_id=request.user.pk)
            )
        )

    def put(self, request: Request, study_id: int) -> Response:
        try:
            definition = StudyDefinition.model_validate(request.data)
        except ValueError:
            return Response({"detail": "Invalid study definition"}, status=400)
        with transaction.atomic():
            study = get_object_or_404(
                Study.objects.select_for_update(),
                pk=study_id,
                created_by_id=request.user.pk,
            )
            study.name = definition.name
            study.hypothesis = definition.hypothesis
            study.description = definition.description
            study.save(
                update_fields=["name", "hypothesis", "description", "updated_at"]
            )
        return Response(study_response(study))

    def delete(self, request: Request, study_id: int) -> Response:
        with transaction.atomic():
            study = get_object_or_404(
                Study.objects.select_for_update(),
                pk=study_id,
                created_by_id=request.user.pk,
            )
            study.delete()
        return Response(status=204)
