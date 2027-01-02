"""Transactional dataset membership migration for reviewed vocabulary changes."""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from lx_dtypes.models.contracts.study_setup import StudySetupDefinition

from endoreg_db.models.administration.app_settings import ApplicationSettings
from endoreg_db.models.aidataset.ai_dataset_split_plan import AIDatasetSplitPlan
from endoreg_db.models.aidataset.aidataset import (
    AIDataSet,
    AIDataSetExportArtifact,
    AIModelTrainingRun,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.other.reference_review import DatasetMigrationLink
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import review_digest
from endoreg_db.services.centers.access import resolve_allowed_center_ids


def current_dataset_id(identifier: int) -> int:
    """Follow replacements for immutable setup receipts. Study copies do not supersede originals."""
    visited: set[int] = set()
    while identifier not in visited:
        visited.add(identifier)
        targets = list(
            DatasetMigrationLink.objects.filter(
                source_id=identifier, resolution__dataset_mode="replace"
            ).values_list("destination_id", flat=True)[:2]
        )
        if not targets:
            return identifier
        if len(targets) != 1:
            raise ValidationError("Ambiguous dataset replacement history.")
        identifier = targets[0]
    raise ValidationError("Circular dataset replacement history.")


# Query the actual link rows so concurrent removals are locked too. The same
# references are redirected, without rewriting historical JSON, on replacement.
def _references() -> list[tuple[type[models.Model], str, tuple[str, ...]]]:
    return [
        (AIDataSet.examinations.through, "aidataset_id", ("patientexamination_id",)),
        (AIDataSet.videos.through, "aidataset_id", ("videofile_id",)),
        (
            AIDataSet.image_annotations.through,
            "aidataset_id",
            ("imageclassificationannotation_id",),
        ),
        (
            AIDataSet.video_annotations.through,
            "aidataset_id",
            ("labelvideosegment_id",),
        ),
        (AIDataSet.import_receipts.through, "aidataset_id", ("studytableimport_id",)),
        (StudyCohort.datasets.through, "aidataset_id", ("studycohort_id",)),
        (VideoFile, "joined_dataset_id", ("center_id",)),
        (ApplicationSettings, "ai_dataset_id", ()),
        (AIModelTrainingRun, "dataset_id", ("status",)),
        (AIDataSetExportArtifact, "dataset_id", ("status",)),
        (AIDatasetSplitPlan, "dataset_id", ()),
    ]


def dataset_snapshot(cohort: StudyCohort | None, *, lock: bool) -> str:
    """Bind the preview to the reviewed datasets, all their owners, uses and jobs."""
    datasets = AIDataSet.objects.order_by("pk")
    if cohort:
        datasets = datasets.filter(pk__in=cohort.datasets.values("pk"))
    if lock:
        datasets = datasets.select_for_update()
    sources = list(datasets)
    ids = [row.pk for row in sources]
    cohorts = StudyCohort.objects.filter(
        pk__in=StudyCohort.objects.filter(datasets__in=ids).values("pk")
    ).order_by("pk")
    if lock:
        cohorts = cohorts.select_for_update()
    digest = sha256()
    for row in [*sources, *cohorts]:
        digest.update(
            review_digest(
                [
                    row._meta.label,
                    row.pk,
                    row.updated_at.isoformat(),
                    [
                        row.owner_id,
                        row.name,
                        row.description,
                        row.is_active,
                        row.is_default_video_dataset,
                        str(row.import_identity),
                        row.ai_model_type,
                        row.dataset_type,
                    ]
                    if isinstance(row, AIDataSet)
                    else [row.created_by_id, row.study_id, row.definition_snapshot],
                ]
            ).encode()
        )
    for model, fk, fields in _references():
        links = model._default_manager.filter(**{fk + "__in": ids}).order_by("pk")
        if lock:
            links = links.select_for_update()
        digest.update(model._meta.label.encode())
        for entries in links.values_list("pk", fk, *fields).iterator():
            digest.update(str(entries).encode())
    return digest.hexdigest()


def _authorize(actor: User, source: AIDataSet, cohorts: list[StudyCohort]) -> None:
    if not getattr(actor, "is_superuser", False) and (
        source.is_default_video_dataset
        or source.owner_id != actor.pk
        or any(c.created_by_id != actor.pk for c in cohorts)
    ):
        raise PermissionDenied(
            "Dataset migration requires ownership of all linked cohorts and the dataset."
        )
    allowed = resolve_allowed_center_ids(actor)
    if allowed is None:
        return
    centers = set(source.examinations.values_list("patient__center_id", flat=True))
    centers.update(source.import_receipts.values_list("center_id", flat=True))
    centers.update(source.videos.values_list("center_id", flat=True))
    centers.update(
        source.get_related_videos_queryset().values_list("center_id", flat=True)
    )
    if not allowed or not centers.issubset(allowed):
        raise PermissionDenied("Dataset migration outside authorized centers.")


def _migrate_definition(cohort: StudyCohort, replacements: dict[int, int]) -> None:
    if not cohort.definition_snapshot:
        return
    document = StudySetupDefinition.model_validate(cohort.definition_snapshot)
    names = {f"dataset_{old}": f"dataset_{new}" for old, new in replacements.items()}
    for dataset in document.datasets:
        dataset.definition_id = names.get(dataset.definition_id, dataset.definition_id)
    for item in document.cohorts:
        item.dataset_refs = [names.get(key, key) for key in item.dataset_refs]
    if {d.definition_id for d in document.datasets} != {
        f"dataset_{pk}" for pk in cohort.datasets.values_list("pk", flat=True)
    }:
        raise ValidationError("Dataset links do not match the saved study definition.")
    major, minor, patch = document.definition_version.split(".")
    document.definition_version = f"{major}.{minor}.{int(patch) + 1}"
    cohort.definition_snapshot = document.model_dump(mode="json")
    cohort.save(update_fields=["definition_snapshot", "updated_at"])


def _replace(source: AIDataSet, target: AIDataSet) -> None:
    if (
        AIModelTrainingRun.objects.filter(dataset=source)
        .exclude(status__in=AIModelTrainingRun.TERMINAL_STATUSES)
        .exists()
        or AIDataSetExportArtifact.objects.filter(
            dataset=source, status=AIDataSetExportArtifact.STATUS_RUNNING
        ).exists()
    ):
        raise ValidationError(
            "Cannot replace a dataset while training or export is active."
        )
    for model, fk, _ in _references():
        if model is AIDataSet.videos.through:
            # The target membership was re-admitted by the clinical lifecycle signal.
            source.videos.clear()
            continue
        model._default_manager.filter(**{fk: source.pk}).update(**{fk: target.pk})
    # Free both unique identifiers in the same transaction before reassigning them.
    AIDataSet.objects.filter(pk=source.pk).update(
        is_default_video_dataset=False, import_identity=None
    )
    target.is_default_video_dataset = source.is_default_video_dataset
    target.import_identity = source.import_identity
    target.save(update_fields=["is_default_video_dataset", "import_identity"])
    deleted, _ = source.delete()
    if deleted != 1:
        raise ValidationError("Unexpected cascading dataset deletion.")


def _affected(resolution: StudyVocabularyResolution) -> set[int]:
    if resolution.cohort:
        return set(resolution.cohort.datasets.values_list("pk", flat=True))
    from .vocabulary_clinical import affected_examination_ids
    from .vocabulary_impact import affected_study_ids

    studies = affected_study_ids(resolution)
    examinations = affected_examination_ids(resolution)
    if (resolution.global_source or "").startswith("terminology:"):
        from endoreg_db.services.reference_data.terminology_review import (
            affected_terminology_examinations,
            affected_terminology_studies,
        )

        studies.update(affected_terminology_studies(resolution))
        examinations.update(affected_terminology_examinations(resolution))
    return _dataset_ids(studies, examinations)


def _dataset_ids(studies: set[int], examinations: set[int]) -> set[int]:
    # Keep unrelated many-to-many joins separate. A single OR query would
    # multiply every frame annotation by every segment in the same dataset.
    datasets = set(
        AIDataSet.objects.filter(study_cohorts__study_id__in=studies).values_list(
            "pk", flat=True
        )
    )
    for relation in (
        "examinations",
        "import_receipts__patient_examination_id",
        "videos__examination_id",
        "joined_videos__examination_id",
        "image_annotations__frame__video__examination_id",
        "video_annotations__video_file__examination_id",
    ):
        datasets.update(
            AIDataSet.objects.filter(**{relation + "__in": examinations})
            .values_list("pk", flat=True)
            .distinct()
        )
    return datasets


def dataset_access_allowed(
    cohort: StudyCohort | None, actor: User, keys: set[tuple[str, str]]
) -> bool:
    """Peer reviews affect every dataset directly attached to the receiving cohort."""
    if not actor.is_active:
        return False
    if getattr(actor, "is_superuser", False):
        return True
    if not cohort or cohort.created_by_id != actor.pk:
        return False
    try:
        for source in cohort.datasets.all():
            _authorize(actor, source, list(StudyCohort.objects.filter(datasets=source)))
    except PermissionDenied:
        return False
    return True


def dataset_preview(
    cohort: StudyCohort | None, actor: User, keys: set[tuple[str, str]]
) -> list[dict[str, object]]:
    """Only show dataset names within the reviewer's full migration scope."""
    if not keys or not dataset_access_allowed(cohort, actor, keys):
        return []
    if cohort:
        datasets = cohort.datasets.all()
    else:
        from endoreg_db.services.reference_data.terminology_review import (
            potential_terminology_impact,
        )

        from .vocabulary_clinical import potential_examination_ids
        from .vocabulary_impact import potential_study_ids

        studies, examinations = potential_terminology_impact(keys)
        studies.update(potential_study_ids(actor, keys))
        examinations.update(potential_examination_ids(keys))
        datasets = AIDataSet.objects.filter(pk__in=_dataset_ids(studies, examinations))
    return [
        {
            "id": source.id,
            "name": (source.name or "").strip() or f"Datensatz #{source.id}",
        }
        for source in datasets.order_by("pk")
    ]


@transaction.atomic
def apply_dataset_mode(resolution: StudyVocabularyResolution) -> None:
    """Run after clinical and collection projections inside the resolution transaction."""
    resolution = StudyVocabularyResolution.objects.select_for_update().get(
        pk=resolution.pk
    )
    mode = resolution.dataset_mode
    if mode is None:
        return
    if mode not in {"per_study", "replace", "in_place"}:
        raise ValidationError("Unknown dataset migration strategy.")
    if not resolution.actor.is_active or (
        not resolution.cohort_id
        and not getattr(resolution.actor, "is_superuser", False)
    ):
        raise PermissionDenied("Dataset migration requires an authorized reviewer.")
    if DatasetMigrationLink.objects.filter(resolution=resolution).exists():
        return
    ids = _affected(resolution)
    rewrites: dict[int, dict[int, int]] = defaultdict(dict)
    for source in (
        AIDataSet.objects.select_for_update().filter(pk__in=ids).order_by("pk")
    ):
        cohorts = list(
            StudyCohort.objects.select_for_update()
            .filter(datasets=source)
            .order_by("pk")
        )
        _authorize(resolution.actor, source, cohorts)
        if mode == "in_place":
            continue
        groups: dict[tuple[int | None, int | None], list[StudyCohort]] = defaultdict(
            list
        )
        if mode == "replace":
            groups[None, None] = cohorts
        else:
            for cohort in cohorts:
                if (
                    resolution.cohort
                    and cohort != resolution.cohort
                    and (
                        not cohort.study_id
                        or cohort.study_id != resolution.cohort.study_id
                    )
                ):
                    continue
                groups[cohort.study_id, None if cohort.study_id else cohort.pk].append(
                    cohort
                )
        for (study_id, _), group in groups.items():
            target = AIDataSet.objects.create(
                name=source.name,
                description=source.description,
                dataset_type=source.dataset_type,
                ai_model_type=source.ai_model_type,
                owner=source.owner,
                is_active=source.is_active,
            )
            old = source.id
            # A joined dataset or a segment link does not grant video export approval.
            # Only copy explicitly admitted videos, checking the lifecycle on each add.
            target.videos.add(*source.videos.values_list("pk", flat=True))
            if mode == "replace":
                _replace(source, target)
            else:
                # A joined video has a single owner FK. Preserve its membership in
                # the copy only when annotation links do not already represent it.
                joined_only = (
                    VideoFile.objects.filter(joined_dataset=source)
                    .exclude(pk__in=source.image_annotations.values("frame__video_id"))
                    .exclude(pk__in=source.video_annotations.values("video_file_id"))
                    .exclude(pk__in=source.videos.values("pk"))
                )
                target.videos.add(*joined_only.values_list("pk", flat=True))
                target.examinations.add(
                    *source.examinations.values_list("pk", flat=True)
                )
                target.image_annotations.add(
                    *source.image_annotations.values_list("pk", flat=True)
                )
                target.video_annotations.add(
                    *source.video_annotations.values_list("pk", flat=True)
                )
                target.import_receipts.add(
                    *source.import_receipts.values_list("pk", flat=True)
                )
                for cohort in group:
                    cohort.datasets.remove(source)
                    cohort.datasets.add(target)
            DatasetMigrationLink.objects.create(
                resolution=resolution,
                source_id=old,
                destination_id=target.id,
                study_id=study_id,
            )
            for cohort in group:
                rewrites[cohort.pk][old] = target.id
    for cohort in StudyCohort.objects.filter(pk__in=rewrites).order_by("pk"):
        _migrate_definition(cohort, rewrites[cohort.pk])
