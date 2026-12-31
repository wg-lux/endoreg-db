"""Vocabulary interpretation of typed study snapshots. Exchange retains originals."""

import json
from collections.abc import Iterator
from itertools import groupby
from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Prefetch
from lx_dtypes.models.contracts.cohort_definition import (
    CohortDefinitionFields,
    CohortFilters,
)
from lx_dtypes.models.contracts.study_analysis import (
    StudyAnalysisDefinition,
    StudyCategorical,
    StudyInference,
    StudyNumericVariable,
    StudyPredicate,
    StudyRule,
)
from lx_dtypes.models.contracts.study_collection import (
    StudyCollectionRecord,
    StudyReportSource,
)
from lx_dtypes.models.contracts.study_metadata import (
    StudyConceptReference,
    StudyMetadata,
)
from lx_dtypes.models.contracts.study_vocabulary import StudyOption
from pydantic import BaseModel

from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_collection_entry import StudyCollectionEntry
from endoreg_db.models.other.study_collection_vocabulary import (
    StudyCollectionVocabularyProjection as Projection,
)
from endoreg_db.models.other.study_collection_vocabulary import (
    StudyCollectionVocabularyReview,
)
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import (
    VocabularyImpact,
    review_digest,
)

# Only typed vocabulary fields, never strings in report text, predicates' string
# values, KB identifiers, configuration overrides, or the pinned assessment.
_FIELDS: dict[type[BaseModel], dict[str, str]] = {
    StudyReportSource: {"author_profession": "profession"},
    CohortFilters: {
        "document_type": "document_type",
        "has_report": "boolean",
        "has_video": "boolean",
    },
    StudyMetadata: {"preferred_report_profession": "profession"},
    StudyConceptReference: {"kind": "concept_kind"},
    StudyAnalysisDefinition: {"status": "analysis_status"},
    StudyPredicate: {"role": "role", "operator": "operator", "value": "boolean"},
    StudyRule: {"mode": "rule_mode"},
    StudyNumericVariable: {"role": "role"},
    StudyInference: {"method": "inference_method", "missing": "missing"},
    StudyCategorical: {
        "method": "categorical_method",
        "design": "design",
        "missing": "missing",
    },
}
_GROUPS = {group for fields in _FIELDS.values() for group in fields.values()}


def _fields(
    node: object, path: tuple[str | int, ...]
) -> Iterator[tuple[tuple[str | int, ...], tuple[str, str]]]:
    if isinstance(node, list):
        for index, item in enumerate(cast(list[object], node)):
            yield from _fields(item, (*path, index))
    elif isinstance(node, BaseModel):
        fields = _FIELDS.get(type(node), {})
        for name in type(node).model_fields:
            value: object = getattr(node, name)
            if fields.get(name) == "boolean":
                if isinstance(value, bool):
                    yield (*path, name), ("boolean", json.dumps(value))
            elif name in fields and isinstance(value, str):
                yield (*path, name), (fields[name], str(value))
            elif name != "vocabulary":
                yield from _fields(value, (*path, name))


def _uses(
    record: StudyCollectionRecord | CohortDefinitionFields,
) -> Iterator[tuple[tuple[str | int, ...], tuple[str, str]]]:
    if isinstance(record, StudyCollectionRecord):
        yield from _fields(record.report_source, ("report_source",))
        yield from _fields(record.cohort_definition, ("cohort_definition",))
    else:
        yield from _fields(record, ())


def _mapped[T: StudyCollectionRecord | CohortDefinitionFields](
    record: T, changes: dict[tuple[str, str], str]
) -> T:
    # Apply each resolution simultaneously (A -> B, B -> C is not A -> C).
    projected = record.model_dump(mode="json")
    matched: set[tuple[str, str]] = set()
    for path, key in _uses(record):
        if key in changes:
            matched.add(key)
            parent = projected[str(path[0])]
            for step in path[1:-1]:
                parent = parent[step]
            parent[path[-1]] = (
                json.loads(changes[key]) if key[0] == "boolean" else changes[key]
            )
    if matched != changes.keys() and isinstance(record, StudyCollectionRecord):
        raise ValidationError("Vocabulary projection no longer matches the snapshot.")
    try:
        return type(record).model_validate_json(json.dumps(projected))
    except ValueError as exc:
        raise ValidationError(
            "Mapping conflicts with the typed study definition."
        ) from exc


def projection_target(row: Projection) -> str | None:
    review: StudyCollectionVocabularyReview | None = getattr(row, "review", None)
    return review.target if review else row.target


def _history(entry: StudyCollectionEntry | StudyCohort) -> list[Projection]:
    loaded: list[Projection] | None = getattr(entry, "_projections", None)
    if loaded is not None:
        return loaded
    rows = (
        Projection.objects.filter(entry=entry)
        if isinstance(entry, StudyCollectionEntry)
        else Projection.objects.filter(cohort=entry)
    )
    return list(rows.select_related("review").order_by("resolution_id", "pk"))


def _project[T: StudyCollectionRecord | CohortDefinitionFields](
    entry: StudyCollectionEntry | StudyCohort, record: T
) -> T:
    for _, rows in groupby(_history(entry), key=lambda row: row.resolution_id):
        changes = {
            (row.group, row.value): target
            for row in rows
            if (target := projection_target(row)) is not None
        }
        if changes:
            record = _mapped(record, changes)
    return record


def projected_record(entry: StudyCollectionEntry) -> StudyCollectionRecord:
    """Local typed read; immutable export continues to use validated_record()."""
    from endoreg_db.services.reference_data.terminology_review import (
        project_terminology,
    )

    return project_terminology(entry, _project(entry, entry.validated_record()))


def _live(
    cohort: StudyCohort, filters: CohortFilters, metadata: StudyMetadata
) -> CohortDefinitionFields:
    return _project(
        cohort,
        CohortDefinitionFields(
            name=cohort.name,
            hypothesis=cohort.hypothesis,
            filters=filters,
            study_metadata=metadata,
        ),
    )


def project_live_definition(
    cohort: StudyCohort, filters: CohortFilters, metadata: StudyMetadata
) -> tuple[CohortFilters, StudyMetadata]:
    definition = _live(cohort, filters, metadata)
    return definition.filters, definition.study_metadata


def _entries(
    cohort: StudyCohort | None, actor: User, keys: set[tuple[str, str]], *, lock: bool
) -> Iterator[
    tuple[
        StudyCollectionEntry | StudyCohort,
        StudyCollectionRecord | CohortDefinitionFields,
        set[tuple[str, str]],
    ]
]:
    if not actor.is_active or not (
        getattr(actor, "is_superuser", False)
        or (cohort is not None and cohort.created_by_id == actor.pk)
    ):
        raise PermissionDenied("Study scope denied.")
    if not any(group in _GROUPS for group, _ in keys):
        return
    live = StudyCohort.objects.order_by("pk")
    if cohort is not None:
        live = live.filter(pk=cohort.pk)
    if lock:
        live = live.select_for_update()
    for current in live.iterator(chunk_size=100):
        definition = _live(
            current,
            CohortFilters.model_validate(current.filters),
            StudyMetadata.model_validate(current.study_metadata),
        )
        matches = keys.intersection(key for _, key in _uses(definition))
        if matches:
            yield current, definition, matches
    entries = (
        StudyCollectionEntry.objects.select_related(
            "cohort", "study", "package_import", "patient_examination__examination"
        )
        .prefetch_related(
            Prefetch(
                "vocabulary_projections",
                queryset=Projection.objects.select_related("review").order_by(
                    "resolution_id", "pk"
                ),
                to_attr="_projections",
            )
        )
        .order_by("pk")
    )
    if cohort is not None:
        entries = entries.filter(cohort=cohort)
    if lock:
        entries = entries.select_for_update(of=("self",))
    for entry in entries.iterator(chunk_size=100):
        record = projected_record(entry)
        matches = keys.intersection(key for _, key in _uses(record))
        if matches:
            yield entry, record, matches


def study_impacts(
    cohort: StudyCohort | None, actor: User, keys: set[tuple[str, str]], *, lock: bool
) -> dict[tuple[str, str], VocabularyImpact]:
    hits: dict[tuple[str, str], list[tuple[str, int | None, str]]] = {
        key: [] for key in keys
    }
    blocked: set[tuple[str, str]] = set()
    for entry, record, matches in _entries(cohort, actor, keys, lock=lock):
        digest = review_digest(record.model_dump(mode="json"))
        identity = (
            str(entry.uuid)
            if isinstance(entry, StudyCollectionEntry)
            else str(entry.definition_uuid)
        )
        study_id = (
            entry.study.pk
            if isinstance(entry, StudyCollectionEntry)
            else entry.study_id
        )
        for key in matches:
            hits[key].append((identity, study_id, digest))
        blocked.update(
            (row.group, row.value)
            for row in _history(entry)
            if projection_target(row) is None
        )
    return {
        key: VocabularyImpact(
            count=len(rows),
            cross_study_count=0,
            can_apply=key not in blocked,
            snapshot_digest=review_digest(rows),
        )
        for key, rows in hits.items()
    }


@transaction.atomic
def apply_study_decisions(
    cohort: StudyCohort | None, actor: User, resolution: StudyVocabularyResolution
) -> None:
    if resolution.cohort != cohort or resolution.actor_id != actor.pk:
        raise PermissionDenied("Resolution scope mismatch.")
    decisions = {
        (d.group, d.value): d
        for d in resolution.validated_decisions()
        if d.action != "reject"
    }
    for entry, record, matches in _entries(cohort, actor, set(decisions), lock=True):
        if any(
            (row.group, row.value) in matches and projection_target(row) is None
            for row in _history(entry)
        ):
            raise ValidationError("Resolve the existing re-edit flag first.")
        changes = {
            key: target
            for key in matches
            if (target := decisions[key].target) is not None
        }
        if changes:
            _mapped(record, changes)
        for group, value in sorted(matches):
            Projection.objects.create(
                entry=entry if isinstance(entry, StudyCollectionEntry) else None,
                cohort=entry if isinstance(entry, StudyCohort) else None,
                resolution=resolution,
                group=group,
                value=value,
                target=decisions[group, value].target,
            )


def potential_study_ids(actor: User, keys: set[tuple[str, str]]) -> set[int]:
    result: set[int] = set()
    for subject, _, _ in _entries(None, actor, keys, lock=False):
        study = subject.study
        if study is not None:
            result.add(study.pk)
    return result


def affected_study_ids(resolution: StudyVocabularyResolution) -> set[int]:
    subjects = Projection.objects.filter(resolution=resolution).values_list(
        "entry__study_id", "cohort__study_id"
    )
    return {pk for ids in subjects for pk in ids if pk is not None}


def review_targets(row: Projection) -> list[StudyOption]:
    from .vocabulary import cohort_metadata, host_study_vocabulary

    cohort = row.scope
    vocabulary = (
        host_study_vocabulary(cohort_metadata(cohort).vocabulary)
        if cohort
        else host_study_vocabulary()
    )
    return [option for option in vocabulary.groups[row.group] if option.selectable]
