from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("endoreg_db", "0131_identity_review_required")]
    operations = [
        migrations.CreateModel(
            name="StudyVocabularyReceipt",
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
                ("cohort_uuid", models.UUIDField()),
                ("revision", models.DateTimeField()),
                ("digest", models.CharField(max_length=64)),
                ("payload", models.JSONField()),
                ("received_at", models.DateTimeField(auto_now_add=True)),
                (
                    "publisher",
                    models.ForeignKey(
                        on_delete=models.PROTECT, to="endoreg_db.networknode"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("cohort_uuid", "revision"),
                        name="unique_cohort_vocabulary_revision",
                    )
                ]
            },
        )
    ]
