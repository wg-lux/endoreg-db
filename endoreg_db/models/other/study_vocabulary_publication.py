"""Immutable publication history independent of local user and study row IDs."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Unpack, cast
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from lx_dtypes.models.contracts.json_types import JsonObject
from lx_dtypes.models.contracts.study_metadata import StudyMetadata
from lx_dtypes.models.contracts.study_vocabulary import StudyVocabularyDecision

from endoreg_db.helpers.typing import DjangoModelSaveKwargs
from endoreg_db.schemas.study_vocabulary_publication import (
    StudyVocabularyPublication,
    VocabularyDecisions,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from endoreg_db.models.hub.network_node import NetworkNode
    from endoreg_db.models.other.study_cohort import StudyCohort


class StudyVocabularyReceipt(models.Model):
    if TYPE_CHECKING:
        resolution: StudyVocabularyResolution
    publisher: models.ForeignKey[NetworkNode] = models.ForeignKey(
        "NetworkNode", on_delete=models.PROTECT
    )
    cohort_uuid: models.UUIDField[UUID, UUID] = models.UUIDField()
    revision: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    digest: models.CharField[str, str] = models.CharField(max_length=64)
    payload: models.JSONField[JsonObject, JsonObject] = models.JSONField()
    received_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["cohort_uuid", "revision"],
                name="unique_cohort_vocabulary_revision",
            )
        ]

    def validated_publication(self) -> StudyVocabularyPublication:
        try:
            publication = StudyVocabularyPublication.model_validate(self.payload)
        except ValueError as exc:
            raise ValidationError("Invalid vocabulary publication") from exc
        if (
            publication.source_node_key != self.publisher.node_key
            or publication.cohort_uuid != self.cohort_uuid
            or datetime.fromisoformat(publication.revision) != self.revision
            or publication.digest != self.digest
        ):
            raise ValidationError("Vocabulary receipt identity or digest mismatch")
        return publication

    def clean(self) -> None:
        super().clean()
        self.validated_publication()
        if self.pk is not None:
            raise ValidationError("Vocabulary receipts are immutable")

    def save(self, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.full_clean()
        super().save(**kwargs)


class StudyVocabularyResolution(models.Model):
    """The reviewed choice set and dataset strategy, committed with all projections."""

    if TYPE_CHECKING:
        receipt_id: int | None
        cohort_id: int | None
        actor_id: int

    receipt: models.OneToOneField[StudyVocabularyReceipt | None] = models.OneToOneField(
        StudyVocabularyReceipt,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="resolution",
    )
    cohort: models.ForeignKey[StudyCohort | None] = models.ForeignKey(
        "StudyCohort", null=True, blank=True, on_delete=models.PROTECT
    )
    global_source: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True, unique=True
    )
    actor: models.ForeignKey[User] = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    decisions: models.JSONField[list[JsonObject], list[JsonObject]] = models.JSONField()
    effective_vocabulary: models.JSONField[JsonObject, JsonObject] = models.JSONField(
        default=dict, blank=True
    )
    snapshot_digest: models.CharField[str, str] = models.CharField(max_length=64)
    dataset_mode: models.CharField[str | None, str | None] = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        choices=[
            ("per_study", "Per study"),
            ("in_place", "In place"),
            ("replace", "Replace"),
        ],
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    receipt__isnull=False,
                    cohort__isnull=False,
                    global_source__isnull=True,
                )
                | models.Q(
                    receipt__isnull=True,
                    cohort__isnull=True,
                    global_source__isnull=False,
                ),
                name="exactly_one_vocabulary_source",
            )
        ]

    def validated_decisions(self) -> list[StudyVocabularyDecision]:
        return VocabularyDecisions.model_validate(
            {
                "decisions": self.decisions,
                "dataset_mode": self.dataset_mode,
            }
        ).decisions

    def clean(self) -> None:
        super().clean()
        if self.pk is not None:
            raise ValidationError("Vocabulary resolutions are immutable.")
        if self.receipt and self.cohort:
            publication = self.receipt.validated_publication()
            if (
                publication.cohort_uuid != self.cohort.definition_uuid
                or publication.study_uuid
                != (self.cohort.study.uuid if self.cohort.study else None)
            ):
                raise ValidationError("Mismatched vocabulary resolution identity.")
        elif not self.global_source or not self.global_source.strip():
            raise ValidationError("Missing vocabulary source.")
        if len(self.snapshot_digest) != 64 or set(self.snapshot_digest) - set(
            "0123456789abcdef"
        ):
            raise ValidationError("Invalid impact snapshot.")
        try:
            self.decisions = [
                cast(JsonObject, row.model_dump(mode="json"))
                for row in self.validated_decisions()
            ]
            StudyMetadata.model_validate({"vocabulary": self.effective_vocabulary})
        except ValueError as exc:
            raise ValidationError("Invalid vocabulary resolution.") from exc

    def save(self, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.full_clean()
        super().save(**kwargs)
