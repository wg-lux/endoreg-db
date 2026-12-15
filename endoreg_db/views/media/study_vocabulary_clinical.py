"""Owner-scoped review of clinical vocabulary changes."""

from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.studies.vocabulary_clinical import (
    clinical_reedits,
    correct_clinical_record,
)
from endoreg_db.views.media.study_vocabulary_entries import (
    VocabularyCorrection,
    optional_cohort_id,
)
from endoreg_db.views.media.table_mappings import TableImportPermission


class StudyVocabularyClinicalView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, TableImportPermission]
    parser_classes = [JSONParser]

    def get(self, request: Request) -> Response:
        return Response(
            clinical_reedits(optional_cohort_id(request), cast(User, request.user))
        )

    def post(self, request: Request) -> Response:
        try:
            correction = VocabularyCorrection.model_validate(request.data)
        except ValueError:
            return Response({"detail": "Invalid correction."}, status=400)
        try:
            correct_clinical_record(
                cast(User, request.user), correction.id, correction.target
            )
        except PermissionError:
            return Response({"detail": "Clinical review unavailable."}, status=403)
        except (ValidationError, ValueError, IntegrityError):
            return Response(
                {"detail": "Clinical review changed. Refresh the queue."}, status=409
            )
        return Response({"id": correction.id})
