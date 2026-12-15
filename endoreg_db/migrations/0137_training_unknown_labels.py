from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("endoreg_db", "0136_study_vocabulary_live")]

    operations = [
        migrations.AlterField(
            model_name="aimodeltrainingrun",
            name="treat_unlabeled_as_negative",
            field=models.BooleanField(default=False),
        ),
    ]
