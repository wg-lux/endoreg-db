# Explore model relationships in the Django shell

After the [quick start](../README.md#quick-start), run this command from the
repository root in the active development shell.

```bash
DEV_DB_ENGINE=django.db.backends.postgresql DJANGO_SETTINGS_MODULE=endoreg_db.config.settings.dev python manage.py shell
```

Paste the Python examples into the shell. They inspect Django's model metadata
without querying records, so you can try them before loading any data.

## Find a patient's examinations

Use `_meta.get_fields()` to discover the relationship name on `Patient`.
The reverse relationship points to `PatientExamination`, which represents an
examination performed on a patient.

```python
from endoreg_db.models.administration.person.patient.patient import Patient

print([f.name for f in Patient._meta.get_fields() if f.name.endswith("examinations")])
# ['patient_examinations']
```

## Trace an indication to its expected interventions

Once you know a field name, `get_field()` tells you what it links to and
whether it can link multiple records on both sides.

```python
from endoreg_db.models.medical.examination.examination_indication import ExaminationIndication

field = ExaminationIndication._meta.get_field("expected_interventions")
print(field.related_model.__name__, field.many_to_many)
# FindingIntervention True
```

## Find labeled video segments

```python
from endoreg_db.models.media.video.video_file import VideoFile

segments = VideoFile._meta.get_field("label_video_segments")
print(segments.related_model.__name__, segments.one_to_many)
# LabelVideoSegment True
```

The [frame annotation support guide](wiki/frame_annotation_current_support.md)
explains how annotations relate to video frames.

## Find classification choices

```python
from endoreg_db.models.medical.finding.finding_classification import FindingClassification

choices = FindingClassification._meta.get_field("choices")
print(choices.related_model.__name__)
# FindingClassificationChoice
```

Type `exit()` to return to the development shell.

## More detail

- [Model layer map](model_layer_map_for_agents.md)
- [Case graph persistence](case_graph_persistence.md)
- [Dataloader YAML authoring](wiki/dataloader_yaml_authoring.md)
