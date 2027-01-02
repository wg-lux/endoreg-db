from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction

from endoreg_db.models.other.tag import Tag
from endoreg_db.models.utils import NameNaturalKeyManager

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from endoreg_db.models import (
        FindingClassification,
        FindingIntervention,
        FindingType,
        InformationSource,
    )


class Finding(models.Model):
    name: models.CharField[Any, Any] = models.CharField(max_length=100, unique=True)
    # German display name; NULL when the catalogue carries none.
    name_de: models.CharField[Any, Any] = models.CharField(
        max_length=255, blank=True, null=True
    )
    description: models.TextField[Any, Any] = models.TextField(blank=True, null=True)
    finding_types: models.ManyToManyField[FindingType, FindingType] = (
        models.ManyToManyField("FindingType", blank=True, related_name="findings")
    )
    finding_interventions: models.ManyToManyField[
        FindingIntervention, FindingIntervention
    ] = models.ManyToManyField(
        "FindingIntervention", blank=True, related_name="findings"
    )
    caused_by_interventions: models.ManyToManyField[
        FindingIntervention, FindingIntervention
    ] = models.ManyToManyField(
        "FindingIntervention", blank=True, related_name="causes_findings"
    )
    finding_classifications: models.ManyToManyField[
        FindingClassification, FindingClassification
    ] = models.ManyToManyField(
        "FindingClassification", blank=True, related_name="findings"
    )
    information_sources: models.ManyToManyField[
        InformationSource, InformationSource
    ] = models.ManyToManyField("InformationSource", blank=True, related_name="findings")
    objects = NameNaturalKeyManager["Finding"]()

    if TYPE_CHECKING:
        from endoreg_db.models import FindingClassification

    def natural_key(self) -> tuple[str]:
        """
        Return a tuple containing the unique natural key for this Finding instance.

        Returns:
            tuple: A single-element tuple with the Finding's name.
        """
        return (str(self.name),)

    def __str__(self) -> str:
        return str(self.name)

    def get_finding_types(self) -> models.QuerySet[FindingType]:
        """
        Return all finding types associated with this finding.

        Returns:
            QuerySet: All related FindingType instances.
        """
        return self.finding_types.all()

    def get_classifications(
        self, classification_type: str = ""
    ) -> models.QuerySet[FindingClassification]:
        """
        Retrieve all classifications associated with this finding, optionally filtered by classification type.

        Parameters:
                classification_type (str, optional): If provided, only classifications with a matching type name are returned.

        Returns:
                list[FindingClassification]: list of related classification objects, filtered by type if specified.
        """
        if classification_type:
            return self.finding_classifications.filter(
                classification_types__name=classification_type
            )
        return self.finding_classifications.all()

    def get_location_classifications(self) -> models.QuerySet[FindingClassification]:
        """
        Retrieve all related FindingClassification objects with classification type 'location'.

        Returns:
            QuerySet: All FindingClassification instances linked to this finding where the classification type name is 'location' (case-insensitive).
        """
        return self.finding_classifications.filter(
            classification_types__name__iexact="location"
        )

    def get_morphology_classifications(
        self,
    ) -> models.QuerySet[FindingClassification]:
        """
        Retrieve all related FindingClassification objects with classification type 'morphology'.

        Returns:
            QuerySet: A queryset of FindingClassification instances associated with this finding and classified as 'morphology'.
        """
        return self.finding_classifications.filter(
            classification_types__name__iexact="morphology"
        )


class FindingTagAssignment(models.Model):
    """One source's assertion that a vocabulary tag describes a finding."""

    class Source(models.TextChoices):
        SYSTEM = "system", "System"
        HUMAN = "human", "Human"

    finding: models.ForeignKey[Finding, Finding] = models.ForeignKey(
        Finding, on_delete=models.CASCADE, related_name="tag_assignments"
    )
    tag: models.ForeignKey[Tag, Tag] = models.ForeignKey(
        Tag, on_delete=models.PROTECT, related_name="finding_assignments"
    )
    source: models.CharField[str, str] = models.CharField(
        max_length=6, choices=Source.choices
    )
    created_by: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        ordering = ["tag__name", "source"]
        constraints = [
            models.UniqueConstraint(
                fields=["finding", "tag", "source"], name="unique_finding_tag_source"
            ),
            models.CheckConstraint(
                condition=models.Q(source="system", created_by__isnull=True)
                | models.Q(source="human", created_by__isnull=False),
                name="finding_tag_source_actor",
            ),
        ]

    @classmethod
    @transaction.atomic
    def assign(
        cls, finding: Finding, name: str, *, actor_id: int | None = None
    ) -> FindingTagAssignment:
        name = name.strip()
        if not name or len(name) > Tag.NAME_MAX_LENGTH:
            raise ValidationError("A finding tag must contain 1 to 100 characters.")
        tag, _ = Tag.objects.get_or_create(name=name)
        assignment, _ = cls.objects.get_or_create(
            finding=finding,
            tag=tag,
            source=cls.Source.SYSTEM if actor_id is None else cls.Source.HUMAN,
            defaults={"created_by_id": actor_id},
        )
        return assignment
