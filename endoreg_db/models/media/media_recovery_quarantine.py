"""Durable receipts for isolated media recovery quarantine."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.db import models

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from endoreg_db.models.hub.upload_job_file import UploadJobFile


class MediaRecoveryQuarantineEntry(models.Model):
    objects = models.Manager["MediaRecoveryQuarantineEntry"]()

    if TYPE_CHECKING:
        inventory_entry_id: int | None
        actor_id: int | None

    # The recovery item UUID is also the immutable filename identity. It has no
    # foreign key so a receipt remains available after removal of its run.
    id: models.UUIDField[UUID, UUID] = models.UUIDField(
        primary_key=True, editable=False
    )
    inventory_entry: models.ForeignKey[UploadJobFile | None] = models.ForeignKey(
        "UploadJobFile", null=True, on_delete=models.SET_NULL
    )
    center_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField(db_index=True)
    )
    video_id: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    actor: models.ForeignKey[User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    sha256: models.CharField[str, str] = models.CharField(max_length=64)
    current_processed_sha256: models.CharField[str, str] = models.CharField(
        max_length=64
    )
    size_bytes: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    file_device: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    file_inode: models.PositiveBigIntegerField[int, int] = (
        models.PositiveBigIntegerField()
    )
    file_mtime_ns: models.BigIntegerField[int, int] = models.BigIntegerField()
    file_ctime_ns: models.BigIntegerField[int, int] = models.BigIntegerField()
    quarantined_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True)
    )
    purge_authorized_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True)
    )
    purged_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(null=True)
    )
