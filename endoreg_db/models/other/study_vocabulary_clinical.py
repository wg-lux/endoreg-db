"""Append-only clinical mapping history and outstanding review requests."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Unpack

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from endoreg_db.helpers.typing import DjangoModelSaveKwargs

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from .study_cohort import StudyCohort
    from .study_vocabulary_publication import StudyVocabularyResolution


class StudyVocabularyClinicalChange(models.Model):
    if TYPE_CHECKING:
        cohort_id: int | None
        actor_id: int
        resolution_id: int
        review_of_id: int | None

    resolution: models.ForeignKey[StudyVocabularyResolution] = models.ForeignKey(
        "StudyVocabularyResolution",
        on_delete=models.PROTECT,
        related_name="clinical_changes",
    )
    actor: models.ForeignKey[User] = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    cohort: models.ForeignKey[StudyCohort | None] = models.ForeignKey(
        "StudyCohort", on_delete=models.PROTECT, null=True, blank=True
    )
    review_of: models.OneToOneField[StudyVocabularyClinicalChange | None] = (
        models.OneToOneField(
            "self",
            on_delete=models.PROTECT,
            null=True,
            blank=True,
            related_name="correction",
        )
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    object_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    center_id: models.PositiveBigIntegerField[int | None, int | None] = (
        models.PositiveBigIntegerField(null=True, blank=True)
    )
    group: models.CharField[str, str] = models.CharField(max_length=32)
    value: models.CharField[str, str] = models.CharField(max_length=255)
    action: models.CharField[str, str] = models.CharField(max_length=16)
    target: models.CharField[str | None, str | None] = models.CharField(
        max_length=255, null=True, blank=True
    )

    class Meta:
        indexes = [
            models.Index(
                fields=["cohort", "kind", "object_id", "id"],
                name="study_clinical_history",
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["resolution", "cohort", "kind", "object_id", "group"],
                condition=models.Q(review_of__isnull=True),
                nulls_distinct=False,
                name="unique_clinical_change",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(action="map", target__isnull=False)
                    | models.Q(
                        action="reedit", target__isnull=True, review_of__isnull=True
                    )
                ),
                name="valid_clinical_change",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.pk is not None:
            raise ValidationError("Clinical mapping history is immutable")
        expected = {
            "patient": "gender",
            "sensitive_meta": "gender",
            "pdf": "document_type",
            "report": "document_type",
            "histology": "document_type",
        }
        if expected.get(self.kind) != self.group or (
            self.action == "map" and not self.target
        ):
            raise ValidationError("Invalid clinical mapping")
        resolution = self.resolution
        if (
            (
                resolution.cohort_id is not None
                and resolution.cohort_id != self.cohort_id
            )
            or (resolution.dataset_mode == "per_study" and self.cohort_id is None)
            or (
                resolution.dataset_mode != "per_study"
                and self.cohort_id != resolution.cohort_id
            )
        ):
            raise ValidationError("Mismatched clinical mapping scope")
        if not self.actor.is_active or (
            not getattr(self.actor, "is_superuser", False)
            and (not self.cohort or self.cohort.created_by_id != self.actor_id)
        ):
            raise ValidationError(
                "Clinical mapping requires the owner or an administrator"
            )
        if not self.review_of_id:
            if self.actor_id != resolution.actor_id or not any(
                (decision.group, decision.value, decision.action, decision.target)
                == (self.group, self.value, self.action, self.target)
                for decision in resolution.validated_decisions()
            ):
                raise ValidationError("Clinical mapping must match its resolution")
        if self.review_of_id:
            original = self.review_of
            fields = (
                "resolution_id",
                "cohort_id",
                "kind",
                "object_id",
                "center_id",
                "group",
                "value",
            )
            if (
                not original
                or original.action != "reedit"
                or any(
                    getattr(self, field) != getattr(original, field) for field in fields
                )
            ):
                raise ValidationError("Review does not match the clinical record")
            from endoreg_db.services.studies.vocabulary_clinical import review_targets

            if self.target not in review_targets(original):
                raise ValidationError("Unavailable clinical vocabulary target")

    def save(self, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.full_clean()
        super().save(**kwargs)
