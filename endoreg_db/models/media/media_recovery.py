"""Persistence for recovery plans and their individual execution receipts."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.db import models
from pydantic import BaseModel, ConfigDict, Field

from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryCheck,
    MediaRecoveryPlannedFinding,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from lx_dtypes.models.contracts.json_types import JsonObject


class RecoveryRunScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    center_ids: list[int] | None = None
    requested_video_ids: list[int] = Field(default_factory=list[int])
    checks: list[MediaRecoveryCheck] | None = None


class MediaRecoveryRun(models.Model):
    objects = models.Manager["MediaRecoveryRun"]()

    if TYPE_CHECKING:
        items: models.Manager[MediaRecoveryItem]

    id: models.UUIDField[UUID, UUID] = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False
    )
    requested_by: models.ForeignKey[User] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="media_recovery_runs",
    )
    scope: models.JSONField[JsonObject, JsonObject] = models.JSONField()
    status: models.CharField[str, str] = models.CharField(max_length=32)
    state_version: models.PositiveIntegerField[int, int] = models.PositiveIntegerField(
        default=0
    )
    applied_from_version: models.PositiveIntegerField[int | None, int | None] = (
        models.PositiveIntegerField(null=True, blank=True)
    )
    plan_digest: models.CharField[str, str] = models.CharField(
        max_length=64, blank=True
    )
    claim_token: models.UUIDField[UUID | None, UUID | None] = models.UUIDField(
        null=True, blank=True
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now_add=True
    )
    updated_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        auto_now=True
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(
                fields=["status", "updated_at"], name="media_recovery_status_idx"
            )
        ]

    def read_scope(self) -> RecoveryRunScope:
        return RecoveryRunScope.model_validate(self.scope)


class MediaRecoveryItem(models.Model):
    objects = models.Manager["MediaRecoveryItem"]()

    if TYPE_CHECKING:
        run_id: UUID

    id: models.UUIDField[UUID, UUID] = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False
    )
    run: models.ForeignKey[MediaRecoveryRun] = models.ForeignKey(
        MediaRecoveryRun,
        on_delete=models.CASCADE,
        related_name="items",
    )
    # A successfully deleted video still has its recovery receipt.
    video_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    finding: models.CharField[str, str] = models.CharField(max_length=64)
    status: models.CharField[str, str] = models.CharField(max_length=32)
    decision: models.CharField[str, str] = models.CharField(max_length=64, blank=True)
    plan_digest: models.CharField[str, str] = models.CharField(max_length=64)
    # Only validated public planner evidence and action codes may be persisted.
    plan: models.JSONField[JsonObject, JsonObject] = models.JSONField()

    class Meta:
        ordering = ["video_id", "pk"]
        indexes = [
            models.Index(fields=["run", "status"], name="media_recovery_item_state_idx")
        ]

    def read_plan(self) -> MediaRecoveryPlannedFinding:
        return MediaRecoveryPlannedFinding.model_validate(self.plan)
