from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("endoreg_db", "0137_training_unknown_labels")]

    operations = [
        migrations.AddField(
            model_name="videohlsartifact",
            name="bulk_backfill",
            field=models.BooleanField(
                default=False,
                db_default=False,
                help_text="Queued at bulk priority until a playback request promotes it.",
            ),
        ),
    ]
