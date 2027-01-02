"""Outstanding terminology corrections, visible only to owners and administrators."""

from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.reference_data.terminology_review import (
    edit_terminology_entry,
    terminology_entries,
)

from .study_vocabulary_entries import VocabularyCorrection, optional_cohort_id
from .table_mappings import TableImportPermission


class TerminologyReviewEntriesView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, TableImportPermission]
    parser_classes = [JSONParser]

    def get(self, request: Request) -> Response:
        try:
            return Response(
                {
                    "entries": terminology_entries(
                        cast(User, request.user), optional_cohort_id(request)
                    )
                }
            )
        except ValueError:
            return Response({"detail": "Reviewed terminology changed."}, status=409)

    def post(self, request: Request) -> Response:
        try:
            body = VocabularyCorrection.model_validate(request.data)
        except ValueError:
            return Response({"detail": "Invalid correction."}, status=400)
        try:
            edit_terminology_entry(cast(User, request.user), body.id, body.target)
        except (ValidationError, ValueError, ObjectDoesNotExist, IntegrityError):
            return Response(
                {"detail": "Correction unavailable or incompatible."}, status=409
            )
        return Response({"status": "applied"})
