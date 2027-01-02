"""Append-only interpretation of an immutable study collection entry."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Unpack

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from lx_dtypes.models.contracts.study_vocabulary import StudyVocabularyDecision

from endoreg_db.helpers.typing import DjangoModelSaveKwargs

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from .study_cohort import StudyCohort
    from .study_collection_entry import StudyCollectionEntry
    from .study_vocabulary_publication import StudyVocabularyResolution


class StudyCollectionVocabularyProjection(models.Model):
    if TYPE_CHECKING:
        resolution_id: int
        entry_id: int | None
        cohort_id: int | None
    objects = models.Manager["StudyCollectionVocabularyProjection"]()
    entry: models.ForeignKey[StudyCollectionEntry | None] = models.ForeignKey(
        "StudyCollectionEntry",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="vocabulary_projections",
    )
    cohort: models.ForeignKey[StudyCohort | None] = models.ForeignKey(
        "StudyCohort",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="vocabulary_projections",
    )
    resolution: models.ForeignKey[StudyVocabularyResolution] = models.ForeignKey(
        "StudyVocabularyResolution", on_delete=models.PROTECT
    )
    group: models.CharField[str, str] = models.CharField(max_length=255)
    value: models.CharField[str, str] = models.CharField(max_length=255)
    target: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "resolution", "group", "value"],
                name="unique_entry_vocabulary_projection",
            ),
            models.UniqueConstraint(
                fields=["cohort", "resolution", "group", "value"],
                name="unique_live_vocabulary_projection",
            ),
            models.CheckConstraint(
                condition=models.Q(entry__isnull=False, cohort__isnull=True)
                | models.Q(entry__isnull=True, cohort__isnull=False),
                name="exactly_one_vocabulary_projection_subject",
            ),
        ]

    @property
    def scope(self) -> StudyCohort | None:
        return self.entry.cohort if self.entry else self.cohort

    @property
    def owner_id(self) -> int:
        if self.entry:
            return self.entry.study.created_by_id
        if self.cohort:
            return self.cohort.created_by_id
        raise ValidationError("Missing projection subject")

    def clean(self) -> None:
        super().clean()
        if self.pk is not None:
            raise ValidationError("Vocabulary projections are immutable")
        if self.resolution.cohort is not None and self.scope != self.resolution.cohort:
            raise ValidationError("Vocabulary projection scope mismatch")
        try:
            decision = StudyVocabularyDecision(
                group=self.group,
                value=self.value,
                action="reedit" if self.target is None else "map",
                target=self.target,
            )
        except ValueError as exc:
            raise ValidationError("Invalid vocabulary projection") from exc
        if decision not in self.resolution.validated_decisions():
            raise ValidationError("Projection must match its resolution")

    def save(self, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.full_clean()
        super().save(**kwargs)


class StudyCollectionVocabularyReview(models.Model):
    objects = models.Manager["StudyCollectionVocabularyReview"]()
    projection: models.OneToOneField[StudyCollectionVocabularyProjection] = (
        models.OneToOneField(
            StudyCollectionVocabularyProjection,
            on_delete=models.PROTECT,
            related_name="review",
        )
    )
    target: models.CharField[str, str] = models.CharField(max_length=255)
    actor: models.ForeignKey[User] = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    def clean(self) -> None:
        super().clean()
        if self.pk is not None or self.projection.target is not None:
            raise ValidationError("Only unresolved flags may be reviewed once")
        from endoreg_db.services.studies.vocabulary_impact import review_targets

        if self.target not in {
            option.value for option in review_targets(self.projection)
        }:
            raise ValidationError("Invalid vocabulary review target")
        if (
            not getattr(self.actor, "is_superuser", False)
            and self.projection.owner_id != self.actor.pk
        ):
            raise ValidationError("Review requires the study owner or an administrator")

    def save(self, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.full_clean()
        super().save(**kwargs)
