"""Append-only migration decisions for live clinical rows and pinned study observations."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Unpack
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from endoreg_db.helpers.typing import DjangoModelSaveKwargs

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from .study_collection_entry import StudyCollectionEntry
    from .study_vocabulary_publication import StudyVocabularyResolution


class TerminologyReviewEntry(models.Model):
    objects = models.Manager["TerminologyReviewEntry"]()
    if TYPE_CHECKING:
        entry_id: int | None
        resolution_id: int
        correction: TerminologyReviewEntry

    uuid: models.UUIDField[UUID, UUID] = models.UUIDField(
        default=uuid4, unique=True, editable=False
    )
    resolution: models.ForeignKey[StudyVocabularyResolution] = models.ForeignKey(
        "StudyVocabularyResolution", on_delete=models.PROTECT
    )
    actor: models.ForeignKey[User] = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    entry: models.ForeignKey[StudyCollectionEntry | None] = models.ForeignKey(
        "StudyCollectionEntry",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="terminology_reviews",
    )
    review_of: models.OneToOneField[TerminologyReviewEntry | None] = (
        models.OneToOneField(
            "self",
            on_delete=models.PROTECT,
            null=True,
            blank=True,
            related_name="correction",
        )
    )
    module: models.CharField[str, str] = models.CharField(max_length=255)
    version: models.CharField[str, str] = models.CharField(max_length=255)
    snapshot_id: models.CharField[str, str] = models.CharField(max_length=71)
    examination_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    ledger: models.BooleanField[bool, bool] = models.BooleanField(default=False)
    object_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    group: models.CharField[str, str] = models.CharField(max_length=32)
    value: models.CharField[str, str] = models.CharField(max_length=255)
    target: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["resolution", "entry", "object_id", "group", "value"],
                condition=models.Q(review_of__isnull=True, entry__isnull=False),
                name="unique_study_terminology_change",
            ),
            models.UniqueConstraint(
                fields=["resolution", "ledger", "object_id", "group", "value"],
                condition=models.Q(review_of__isnull=True, entry__isnull=True),
                name="unique_clinical_term_change",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.pk is not None or not (self.resolution.global_source or "").startswith(
            "terminology:"
        ):
            raise ValidationError("Expected a new terminology review.")
        if self.review_of:
            source = self.review_of
            fields = (
                "module",
                "version",
                "snapshot_id",
                "examination_id",
                "ledger",
                "object_id",
                "group",
                "value",
                "resolution_id",
                "entry_id",
            )
            if (
                source.target is not None
                or not self.target
                or any(getattr(source, k) != getattr(self, k) for k in fields)
            ):
                raise ValidationError(
                    "The re-edit does not match the outstanding entry."
                )
        elif self.actor != self.resolution.actor or not any(
            (d.group, d.value, d.target) == (self.group, self.value, self.target)
            and d.action != "reject"
            for d in self.resolution.validated_decisions()
        ):
            raise ValidationError("Entry does not match the approved resolution.")

    def save(self, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.full_clean()
        super().save(**kwargs)
