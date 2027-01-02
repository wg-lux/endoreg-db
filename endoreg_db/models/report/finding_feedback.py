"""Append-only reporting annotations. Never persist clinical evidence text here."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Unpack

from django.core.exceptions import ValidationError
from django.db import models
from lx_dtypes.models.contracts.json_types import JsonObject

from endoreg_db.helpers.typing import DjangoModelSaveKwargs

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from endoreg_db.models.medical.patient.patient_examination import PatientExamination


class FindingFeedback(models.Model):
    if TYPE_CHECKING:
        examination_id: int

    examination: models.ForeignKey[PatientExamination] = models.ForeignKey(
        "PatientExamination", on_delete=models.CASCADE
    )
    reviewer: models.ForeignKey[User] = models.ForeignKey(
        "auth.User", on_delete=models.PROTECT
    )
    event_key: models.CharField[str, str] = models.CharField(max_length=64, unique=True)
    event: models.JSONField[JsonObject, JsonObject] = models.JSONField()
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )

    def clean(self) -> None:
        from lx_dtypes.models.contracts.finding_extraction import FindingReviewEvent

        super().clean()
        try:
            event = FindingReviewEvent.model_validate(self.event)
        except ValueError as exc:
            raise ValidationError({"event": "Invalid reporting review event."}) from exc
        if event.patient_examination_id != self.examination_id:
            raise ValidationError({"event": "Mismatched examination."})

    def save(self, *args: object, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        if not self._state.adding:
            raise ValidationError("Report feedback is immutable.")
        self.full_clean()
        super().save(*args, **kwargs)
