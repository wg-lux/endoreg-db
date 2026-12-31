"""Flagged collection entries, restricted to local owners and administrators."""

from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.shortcuts import get_object_or_404
from lx_dtypes.models.model import StrictContractModel
from pydantic import Field
from rest_framework.exceptions import ValidationError as RequestError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_collection_entry import StudyCollectionEntry
from endoreg_db.models.other.study_collection_vocabulary import (
    StudyCollectionVocabularyProjection as Projection,
)
from endoreg_db.models.other.study_collection_vocabulary import (
    StudyCollectionVocabularyReview,
)
from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.studies.vocabulary import cohort_metadata
from endoreg_db.services.studies.vocabulary_impact import (
    projected_record,
    projection_target,
    review_targets,
)

from .table_mappings import TableImportPermission


class VocabularyCorrection(StrictContractModel):
    id: int = Field(gt=0, lt=2**63)
    target: str = Field(min_length=1, max_length=255)


def optional_cohort_id(request: Request) -> int | None:
    ids = request.query_params.getlist("cohort_id")
    if not ids:
        return None
    if (
        len(ids) != 1
        or len(ids[0]) > 19
        or not ids[0].isascii()
        or not ids[0].isdecimal()
        or not 0 < int(ids[0]) < 2**63
    ):
        raise RequestError({"detail": "Invalid cohort ID."})
    return int(ids[0])


def _visible(actor: User) -> QuerySet[Projection]:
    rows = Projection.objects.select_related(
        "entry__cohort__study",
        "entry__study",
        "cohort__study",
        "resolution__receipt",
        "review",
    )
    if not getattr(actor, "is_superuser", False):
        rows = rows.filter(
            Q(entry__study__created_by=actor) | Q(cohort__created_by=actor)
        )
    return rows.order_by("pk")


def _item(
    row: Projection, choices: dict[tuple[int | None, str], list[dict[str, str]]]
) -> dict[str, object]:
    cohort = row.scope
    if row.entry:
        identity = row.entry.uuid
        name = cohort.name if cohort else row.entry.study.name
    elif cohort:
        identity = cohort.definition_uuid
        name = cohort.name
    else:
        raise ValidationError("Missing vocabulary review subject.")
    receipt = row.resolution.receipt
    target = projection_target(row)
    key = (cohort.pk if cohort else None, row.group)
    if target is None and key not in choices:
        choices[key] = [
            {"value": o.value, "de": o.de, "en": o.en} for o in review_targets(row)
        ]
    return {
        "id": row.pk,
        "entry_uuid": str(identity),
        "kind": "entry" if row.entry else "cohort",
        "group": row.group,
        "value": row.value,
        "target": target,
        "needs_reedit": target is None,
        "revision": (
            receipt.revision if receipt else row.resolution.created_at
        ).isoformat(),
        "cohort_id": cohort.pk if cohort else None,
        "cohort_name": name,
        "targets": choices[key] if target is None else [],
    }


class StudyVocabularyEntriesView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, TableImportPermission]
    parser_classes = [JSONParser]

    def get(self, request: Request) -> Response:
        rows = _visible(cast(User, request.user))
        cohort_id = optional_cohort_id(request)
        if cohort_id is not None:
            rows = rows.filter(Q(entry__cohort_id=cohort_id) | Q(cohort_id=cohort_id))
        else:
            rows = rows.filter(target__isnull=True, review__isnull=True)
        choices: dict[tuple[int | None, str], list[dict[str, str]]] = {}
        return Response({"entries": [_item(row, choices) for row in rows]})

    def post(self, request: Request) -> Response:
        actor = cast(User, request.user)
        try:
            body = VocabularyCorrection.model_validate(request.data)
        except ValueError:
            return Response({"detail": "Invalid review."}, status=400)
        try:
            with transaction.atomic():
                row = get_object_or_404(_visible(actor), pk=body.id)
                subject = (
                    StudyCollectionEntry.objects.select_for_update().get(
                        pk=row.entry_id
                    )
                    if row.entry_id
                    else StudyCohort.objects.select_for_update().get(pk=row.cohort_id)
                )
                if projection_target(row) is not None:
                    return Response({"detail": "Entry already resolved."}, status=409)
                StudyCollectionVocabularyReview.objects.create(
                    projection=row, actor=actor, target=body.target
                )
                if isinstance(subject, StudyCollectionEntry):
                    projected_record(subject)
                else:
                    cohort_metadata(subject)
                return Response(_item(_visible(actor).get(pk=row.pk), {}))
        except (IntegrityError, ValidationError, ValueError):
            return Response(
                {"detail": "Review conflicts with the current study."}, status=409
            )
