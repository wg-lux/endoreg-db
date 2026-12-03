import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("endoreg_db", "0126_report_source_documents"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="MediaRecoveryRun",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("scope", models.JSONField()),
                ("status", models.CharField(max_length=32)),
                ("state_version", models.PositiveIntegerField(default=0)),
                (
                    "applied_from_version",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                ("plan_digest", models.CharField(blank=True, max_length=64)),
                ("claim_token", models.UUIDField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "requested_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="media_recovery_runs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "-pk"],
                "indexes": [
                    models.Index(
                        fields=["status", "updated_at"],
                        name="media_recovery_status_idx",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="MediaRecoveryItem",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("video_id", models.PositiveBigIntegerField()),
                ("finding", models.CharField(max_length=64)),
                ("status", models.CharField(max_length=32)),
                ("decision", models.CharField(blank=True, max_length=64)),
                ("plan_digest", models.CharField(max_length=64)),
                ("plan", models.JSONField()),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="items",
                        to="endoreg_db.mediarecoveryrun",
                    ),
                ),
            ],
            options={
                "ordering": ["video_id", "pk"],
                "indexes": [
                    models.Index(
                        fields=["run", "status"], name="media_recovery_item_state_idx"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="MediaRecoveryQuarantineEntry",
            fields=[
                (
                    "id",
                    models.UUIDField(editable=False, primary_key=True, serialize=False),
                ),
                ("center_id", models.PositiveBigIntegerField(db_index=True)),
                ("video_id", models.PositiveBigIntegerField()),
                ("sha256", models.CharField(max_length=64)),
                ("current_processed_sha256", models.CharField(max_length=64)),
                ("size_bytes", models.PositiveBigIntegerField()),
                ("file_device", models.PositiveBigIntegerField()),
                ("file_inode", models.PositiveBigIntegerField()),
                ("file_mtime_ns", models.BigIntegerField()),
                ("file_ctime_ns", models.BigIntegerField()),
                ("quarantined_at", models.DateTimeField(null=True)),
                ("purge_authorized_at", models.DateTimeField(null=True)),
                ("purged_at", models.DateTimeField(null=True)),
                (
                    "actor",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "inventory_entry",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="endoreg_db.uploadjobfile",
                    ),
                ),
            ],
        ),
    ]
