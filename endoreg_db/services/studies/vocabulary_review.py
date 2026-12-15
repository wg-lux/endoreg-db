"""Review one published vocabulary atomically against the visible local state."""

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import QuerySet
from lx_dtypes.models.contracts.study_metadata import StudyMetadata
from lx_dtypes.models.contracts.study_vocabulary import resolve_vocabulary
from rest_framework.exceptions import PermissionDenied

from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyReceipt,
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import (
    VocabularyReviewRequest,
    review_digest,
)
from endoreg_db.services.studies.vocabulary import (
    VocabularyState,
    deployment_vocabulary,
    effective_vocabulary_digest,
    vocabulary_state,
)
from endoreg_db.services.studies.vocabulary_clinical import (
    apply_patient_decisions,
    patient_impacts,
)
from endoreg_db.services.studies.vocabulary_datasets import (
    apply_dataset_mode,
    dataset_access_allowed,
    dataset_preview,
    dataset_snapshot,
)
from endoreg_db.services.studies.vocabulary_impact import (
    apply_study_decisions,
    study_impacts,
)
from endoreg_db.services.studies.vocabulary_publication import VocabularyConflict


def _scope(actor: User) -> QuerySet[StudyCohort]:
    if not actor.is_active:
        raise PermissionDenied()
    cohorts = StudyCohort.objects.select_related("study")
    return (
        cohorts
        if bool(getattr(actor, "is_superuser", False))
        else cohorts.filter(created_by_id=actor.pk)
    )


def _preview(
    actor: User,
    cohort: StudyCohort,
    state: VocabularyState,
    *,
    lock: bool,
) -> tuple[dict[str, object], set[tuple[str, str]]]:
    receipt = state.receipt
    if not receipt or not state.conflicts:
        raise VocabularyConflict("Review no longer pending")
    publication = receipt.validated_publication()
    keys = {(item.group, item.value) for item in state.conflicts}
    studies = study_impacts(cohort, actor, keys, lock=lock)
    clinical = patient_impacts(cohort, actor, keys, lock=lock)
    dataset_access = dataset_access_allowed(cohort, actor, keys)
    allowed = {
        key
        for key in keys
        if dataset_access and studies[key].can_apply and clinical[key].can_apply
    }
    rows: list[dict[str, object]] = []
    for item in state.conflicts:
        key = (item.group, item.value)
        rows.append(
            {
                **item.model_dump(mode="json", exclude={"targets"}),
                "targets": [
                    target.model_dump(mode="json", include={"value", "de", "en"})
                    for target in item.targets
                ],
                "study_count": studies[key].count,
                "clinical_count": clinical[key].count,
                "cross_study_count": studies[key].cross_study_count
                + clinical[key].cross_study_count,
                "can_apply": key in allowed,
            }
        )
    digest = review_digest(
        {
            "actor": actor.pk,
            "cohort": cohort.pk,
            "receipt": receipt.digest,
            "previous": effective_vocabulary_digest(state.metadata.vocabulary),
            "impacts": [
                (
                    key,
                    studies[key].model_dump(mode="json"),
                    clinical[key].model_dump(mode="json"),
                )
                for key in sorted(keys)
            ],
            "datasets": dataset_snapshot(cohort, lock=lock),
            "dataset_access": dataset_access,
        }
    )
    return {
        "id": receipt.pk,
        "cohort_id": cohort.pk,
        "cohort_name": cohort.name,
        "source_node_key": publication.source_node_key,
        "revision": publication.revision,
        "digest": receipt.digest,
        "snapshot_digest": digest,
        "conflicts": rows,
        "datasets": dataset_preview(cohort, actor, keys),
    }, allowed


def pending_reviews(actor: User) -> list[dict[str, object]]:
    from endoreg_db.services.reference_data.migration_review import global_reviews

    rows: list[dict[str, object]] = []
    for cohort in _scope(actor).filter(
        definition_uuid__in=StudyVocabularyReceipt.objects.values("cohort_uuid")
    ):
        state = vocabulary_state(cohort)
        if state.conflicts:
            rows.append(_preview(actor, cohort, state, lock=False)[0])
    rows.extend(global_reviews(actor))
    return rows


def resolve_review(actor: User, request_data: object) -> dict[str, str]:
    from endoreg_db.services.reference_data.migration_review import resolve_global

    review = VocabularyReviewRequest.model_validate(request_data)
    if review.id < 0:
        return resolve_global(actor, review.model_dump(mode="json", exclude_none=True))

    return _resolve_scoped(actor, review)


@transaction.atomic
def _resolve_scoped(actor: User, review: VocabularyReviewRequest) -> dict[str, str]:
    source = StudyVocabularyReceipt.objects.filter(pk=review.id).values("cohort_uuid")
    cohort = (
        _scope(actor)
        .select_for_update(of=("self",))
        .filter(definition_uuid__in=source)
        .first()
    )
    if not cohort:
        raise PermissionDenied()
    state = vocabulary_state(cohort)
    receipt = state.receipt
    if not receipt or receipt.pk != review.id or receipt.digest != review.digest:
        raise VocabularyConflict("Publication changed")
    preview, allowed = _preview(actor, cohort, state, lock=True)
    if review.snapshot_digest != preview["snapshot_digest"]:
        raise VocabularyConflict("Impact changed")
    if review.dataset_mode is None:
        if {(d.group, d.value) for d in review.decisions} != {
            (c.group, c.value) for c in state.conflicts
        }:
            raise ValueError("Missing or unknown conflict")
        effective = state.metadata.vocabulary
    else:
        effective = resolve_vocabulary(
            state.metadata.vocabulary,
            receipt.validated_publication().vocabulary,
            review.decisions,
            deployment=deployment_vocabulary(),
        )
    if any(
        d.action != "reject" and (d.group, d.value) not in allowed
        for d in review.decisions
    ):
        raise PermissionDenied()
    resolution = StudyVocabularyResolution.objects.create(
        receipt=receipt,
        cohort=cohort,
        actor=actor,
        snapshot_digest=review.snapshot_digest,
        dataset_mode=review.dataset_mode,
        decisions=[d.model_dump(mode="json") for d in review.decisions],
        effective_vocabulary=StudyMetadata(vocabulary=effective)
        .model_dump(mode="json")
        .get("vocabulary", {}),
    )
    if review.dataset_mode is None:
        return {"status": "rejected"}
    apply_study_decisions(cohort, actor, resolution)
    apply_patient_decisions(cohort, actor, resolution)
    apply_dataset_mode(resolution)
    return {"status": "applied"}
