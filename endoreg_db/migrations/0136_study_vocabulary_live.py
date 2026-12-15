import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("endoreg_db", "0135_terminology_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="studycollectionvocabularyprojection",
            name="cohort",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="vocabulary_projections",
                to="endoreg_db.studycohort",
            ),
        ),
        migrations.AlterField(
            model_name="studycollectionvocabularyprojection",
            name="entry",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="vocabulary_projections",
                to="endoreg_db.studycollectionentry",
            ),
        ),
        migrations.AddConstraint(
            model_name="studycollectionvocabularyprojection",
            constraint=models.UniqueConstraint(
                fields=("cohort", "resolution", "group", "value"),
                name="unique_live_vocabulary_projection",
            ),
        ),
        migrations.AddConstraint(
            model_name="studycollectionvocabularyprojection",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("cohort__isnull", True), ("entry__isnull", False)),
                    models.Q(("cohort__isnull", False), ("entry__isnull", True)),
                    _connector="OR",
                ),
                name="exactly_one_vocabulary_projection_subject",
            ),
        ),
    ]
