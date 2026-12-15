"""Persist only the identity of a blocked package and dataset migration lineage."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from django.core.validators import RegexValidator
from django.db import models

if TYPE_CHECKING:
    from .study_vocabulary_publication import StudyVocabularyResolution


class ReferenceReview(models.Model):
    class Kind(models.TextChoices):
        CATALOGUE = "catalogue"
        TERMINOLOGY = "terminology"

    kind: models.CharField[str, str] = models.CharField(
        max_length=16, choices=Kind.choices
    )
    module: models.CharField[str, str] = models.CharField(max_length=255)
    version: models.CharField[str, str] = models.CharField(max_length=255)
    # One package pair can need another review when new records arrive before activation.
    package_digest: models.CharField[str, str] = models.CharField(max_length=64)
    projection: models.CharField[str, str] = models.CharField(
        max_length=2048, default="all"
    )
    digest: models.CharField[str, str] = models.CharField(
        max_length=64, unique=True, validators=[RegexValidator(r"^[0-9a-f]{64}$")]
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    @property
    def source(self) -> str:
        return f"{self.kind}:{self.digest}"


class DatasetMigrationLink(models.Model):
    """IDs remain meaningful audit evidence even after an explicit replacement."""

    resolution: models.ForeignKey[StudyVocabularyResolution] = models.ForeignKey(
        "StudyVocabularyResolution", on_delete=models.PROTECT
    )
    source_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    destination_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    study_id: models.PositiveBigIntegerField[int | None, int | None] = (
        models.PositiveBigIntegerField(null=True)
    )
