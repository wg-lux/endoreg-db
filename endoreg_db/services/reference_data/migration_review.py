"""Queue blocked catalogue imports and terminology selections by exact identity."""

from django.contrib.auth.models import User
from lx_dtypes.models.contracts.reference_catalog import GenderReference, ReferenceKind
from lx_dtypes.models.contracts.reference_catalog_snapshot import (
    ReferenceCatalogSnapshot,
)
from lx_dtypes.terminology.terminology_loader import get_terminology_service
from pydantic import BaseModel, ConfigDict, Field
from rest_framework.exceptions import PermissionDenied

from endoreg_db.models.other.gender import Gender
from endoreg_db.models.other.reference_review import ReferenceReview
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import (
    VocabularyReviewRequest,
    review_digest,
)
from endoreg_db.services.studies.vocabulary import host_study_vocabulary
from endoreg_db.services.studies.vocabulary_publication import VocabularyConflict

from .catalog import (
    catalog_snapshot,
    import_reference_catalog_in_transaction,
    plan_reference_catalog,
    reference_catalog_transaction,
    select_catalog,
)


class _Choice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    value: str
    de: str
    en: str


class _Conflict(_Choice):
    group: str
    reason: str
    study_count: int = 0
    clinical_count: int = 0
    cross_study_count: int = 0
    can_apply: bool = False
    targets: list[_Choice] = Field(default_factory=list[_Choice])
    evidence: object = Field(default=None, alias="_impact")


def _queue(
    kind: ReferenceReview.Kind,
    module: str,
    version: str,
    digest: str,
    projection: str = "all",
    *,
    package_digest: str | None = None,
) -> ReferenceReview:
    review, _ = ReferenceReview.objects.get_or_create(
        kind=kind,
        module=module,
        version=version,
        digest=digest,
        package_digest=package_digest or digest,
        projection=projection,
    )
    return review


def queue_catalogue(snapshot: ReferenceCatalogSnapshot) -> None:
    _queue(
        ReferenceReview.Kind.CATALOGUE,
        snapshot.identity.knowledge_base_module,
        snapshot.identity.knowledge_base_version,
        snapshot.snapshot_id.removeprefix("sha256:"),
        snapshot.projection,
    )


def review_package_digest(resolution: StudyVocabularyResolution) -> str:
    source = resolution.global_source or ""
    if not source.startswith("terminology:"):
        raise ValueError("Not a terminology resolution")
    digest = source.removeprefix("terminology:")
    review = ReferenceReview.objects.filter(
        kind=ReferenceReview.Kind.TERMINOLOGY, digest=digest
    ).first()
    return review.package_digest if review else digest


def require_terminology_review(module: str, version: str) -> None:
    from .terminology_review import (
        is_terminology_upgrade,
        terminology_conflicts,
        terminology_digest,
    )

    if not is_terminology_upgrade(module, version):
        # A detour through an unrelated module must not bypass a pending or rejected review.
        for request in ReferenceReview.objects.filter(
            kind=ReferenceReview.Kind.TERMINOLOGY, module=module, version=version
        ):
            decision = StudyVocabularyResolution.objects.filter(
                global_source=request.source
            ).first()
            if decision is None or any(
                item.action == "reject" for item in decision.validated_decisions()
            ):
                raise ValueError(
                    "Terminology change requires migration review from its original module."
                )
        return
    package = terminology_digest(module, version)
    # Reuse an unresolved request. A previous approval covers only its reviewed rows.
    digest = package
    while resolution := StudyVocabularyResolution.objects.filter(
        global_source=f"terminology:{digest}"
    ).first():
        if any(item.action == "reject" for item in resolution.validated_decisions()):
            raise ValueError(
                "Terminology change requires migration review and was rejected."
            )
        digest = review_digest([package, resolution.pk])
    if not terminology_conflicts(module, version, lock=False):
        return
    _queue(
        ReferenceReview.Kind.TERMINOLOGY,
        module,
        version,
        digest,
        package_digest=package,
    )
    raise ValueError("Terminology change requires migration review before activation.")


def _snapshot(review: ReferenceReview) -> ReferenceCatalogSnapshot:
    package = get_terminology_service().load(review.module, review.version)
    kinds: set[ReferenceKind] = (
        set()
        if review.projection == "all"
        else {ReferenceKind(s) for s in review.projection.split(",")}
    )
    snapshot = select_catalog(catalog_snapshot(package), kinds)
    if snapshot.snapshot_id != f"sha256:{review.digest}":
        raise VocabularyConflict("Catalogue content changed")
    return snapshot


def _catalogue_conflicts(
    review: ReferenceReview, actor: User, lock: bool
) -> list[_Conflict]:
    from endoreg_db.services.studies.vocabulary_clinical import patient_impacts
    from endoreg_db.services.studies.vocabulary_impact import study_impacts

    snapshot = _snapshot(review)
    plan = plan_reference_catalog(snapshot, adopt_existing=True)
    records = {
        record.name: record
        for record in snapshot.payload.records
        if isinstance(record, GenderReference)
    }
    rows = Gender.objects.filter(name__in=records).order_by("pk")
    if lock:
        rows = rows.select_for_update()
    existing = {row.pk: row for row in rows}
    selectable = {
        item.value: item
        for item in host_study_vocabulary().groups["gender"]
        if item.selectable
    }
    targets = [
        _Choice(value=name, de=option.de, en=option.en)
        for name, option in selectable.items()
        if name in records and sum(row.name == name for row in existing.values()) == 1
    ]
    result = [
        _Conflict(
            group="catalogue",
            value=str(i),
            de=reason,
            en=reason,
            reason="catalogue_conflict",
        )
        for i, reason in enumerate(plan.conflicts)
    ]
    keys = {
        (item.kind.value, item.identity.name)
        for item in plan.changes
        if item.action == "conflict" and item.kind == ReferenceKind.GENDER
    }
    patients = patient_impacts(None, actor, keys, lock=lock) if keys else {}
    studies = study_impacts(None, actor, keys, lock=lock) if keys else {}
    for item in plan.changes:
        if item.action != "conflict":
            continue
        name = item.identity.name
        key = (item.kind.value, name)
        value = (
            name if item.identity.version is None else f"{name}@{item.identity.version}"
        )
        conflict = _Conflict(
            group=item.kind.value,
            value=value,
            de=name,
            en=name,
            reason="catalogue_conflict",
            _impact=item.model_dump(mode="json"),
        )
        if (
            key in keys
            and item.row_id is not None
            and set(item.differing_fields) <= {"description", "abbreviation"}
        ):
            row = existing[item.row_id]
            conflict.de = row.name_de or name
            conflict.targets = targets
            clinical, study = patients[key], studies[key]
            conflict.can_apply = clinical.can_apply and study.can_apply
            conflict.clinical_count = clinical.count
            conflict.study_count = study.count
            conflict.cross_study_count = (
                clinical.cross_study_count + study.cross_study_count
            )
            conflict.evidence = [
                item.model_dump(mode="json"),
                row.name_de,
                row.description,
                row.abbreviation,
                clinical.snapshot_digest,
                study.snapshot_digest,
            ]
        result.append(conflict)
    return result


def _preview(
    review: ReferenceReview, actor: User, *, lock: bool
) -> tuple[list[_Conflict], str]:
    from endoreg_db.services.studies.vocabulary_datasets import dataset_snapshot

    if review.kind == ReferenceReview.Kind.TERMINOLOGY:
        from .terminology_review import terminology_conflicts, terminology_digest

        if terminology_digest(review.module, review.version) != review.package_digest:
            raise VocabularyConflict("Terminology selection changed")
        rows = [
            _Conflict.model_validate(item)
            for item in terminology_conflicts(review.module, review.version, lock=lock)
        ]
    else:
        rows = _catalogue_conflicts(review, actor, lock)
    signature = review_digest(
        [
            actor.pk,
            review.source,
            [item.model_dump(mode="json") for item in rows],
            dataset_snapshot(None, lock=lock),
        ]
    )
    return rows, signature


def global_reviews(actor: User) -> list[dict[str, object]]:
    from endoreg_db.services.studies.vocabulary_datasets import dataset_preview

    if not actor.is_active or not getattr(actor, "is_superuser", False):
        return []
    resolved = set(
        StudyVocabularyResolution.objects.exclude(global_source=None).values_list(
            "global_source", flat=True
        )
    )
    result: list[dict[str, object]] = []
    for review in ReferenceReview.objects.order_by("pk"):
        if review.source in resolved:
            continue
        try:
            rows, signature = _preview(review, actor, lock=False)
        except VocabularyConflict:
            # Superseded package pairs cannot be selected or resolved under an old digest.
            continue
        if rows:
            result.append(
                dict(
                    id=-review.pk,
                    cohort_id=None,
                    cohort_name=f"{review.module} @ {review.version}",
                    source_node_key=review.kind,
                    revision=review.created_at.isoformat(),
                    digest=review.digest,
                    snapshot_digest=signature,
                    datasets=dataset_preview(
                        None, actor, {(r.group, r.value) for r in rows}
                    ),
                    conflicts=[row.model_dump(exclude={"evidence"}) for row in rows],
                )
            )
    return result


def _apply_catalogue(
    review: ReferenceReview, actor: User, resolution: StudyVocabularyResolution
) -> None:
    from endoreg_db.services.studies.vocabulary_clinical import apply_patient_decisions
    from endoreg_db.services.studies.vocabulary_impact import apply_study_decisions

    snapshot = _snapshot(review)
    apply_patient_decisions(None, actor, resolution)
    apply_study_decisions(None, actor, resolution)
    names = {item.value for item in resolution.validated_decisions()}
    for record in snapshot.payload.records:
        if isinstance(record, GenderReference) and record.name in names:
            row = Gender.objects.get(name=record.name)
            row.description, row.abbreviation = record.description, record.abbreviation
            row.save(update_fields=["description", "abbreviation"])
    import_reference_catalog_in_transaction(snapshot, adopt_existing=True)


def resolve_global(actor: User, request_data: object) -> dict[str, str]:
    from endoreg_db.services.studies.vocabulary_datasets import apply_dataset_mode

    if not actor.is_active or not getattr(actor, "is_superuser", False):
        raise PermissionDenied()
    payload = VocabularyReviewRequest.model_validate(request_data)
    if payload.id >= 0:
        raise ValueError("Expected global review ID")
    with reference_catalog_transaction():
        review = (
            ReferenceReview.objects.select_for_update()
            .filter(pk=-payload.id, digest=payload.digest)
            .first()
        )
        if (
            not review
            or StudyVocabularyResolution.objects.filter(
                global_source=review.source
            ).exists()
        ):
            raise VocabularyConflict("Review already resolved or changed")
        rows, signature = _preview(review, actor, lock=True)
        allowed = {(row.group, row.value): row for row in rows}
        if signature != payload.snapshot_digest or len(allowed) != len(rows):
            raise VocabularyConflict("Migration impact changed")
        if set(allowed) != {(item.group, item.value) for item in payload.decisions}:
            raise ValueError("A decision for every conflict is required")
        rejected = any(item.action == "reject" for item in payload.decisions)
        if rejected and payload.dataset_mode is not None:
            raise ValueError("Package changes must be rejected together")
        for item in payload.decisions:
            row = allowed[item.group, item.value]
            if item.action != "reject" and not row.can_apply:
                raise ValueError("Cannot automatically reconcile this reference")
            if item.action == "map" and item.target not in {
                target.value for target in row.targets
            }:
                raise ValueError("Invalid replacement")
        resolution = StudyVocabularyResolution.objects.create(
            global_source=review.source,
            actor=actor,
            decisions=[item.model_dump(mode="json") for item in payload.decisions],
            snapshot_digest=signature,
            dataset_mode=payload.dataset_mode,
        )
        if rejected:
            return {"status": "rejected"}
        if review.kind == ReferenceReview.Kind.TERMINOLOGY:
            from .terminology_review import apply_terminology_decisions

            apply_terminology_decisions(review.module, review.version, resolution)
        else:
            _apply_catalogue(review, actor, resolution)
        apply_dataset_mode(resolution)
        return {"status": "applied"}
