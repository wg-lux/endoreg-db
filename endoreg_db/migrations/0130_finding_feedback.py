from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("endoreg_db", "0129_audit_integrity_status"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="FindingFeedback",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("event_key", models.CharField(max_length=64, unique=True)),
                ("event", models.JSONField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "examination",
                    models.ForeignKey(
                        on_delete=models.CASCADE, to="endoreg_db.patientexamination"
                    ),
                ),
                (
                    "reviewer",
                    models.ForeignKey(
                        on_delete=models.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
        )
    ]
