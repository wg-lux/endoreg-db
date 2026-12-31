"""Transactional salt migration of existing identities, including legacy enrollment."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime
from functools import wraps
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, field_validator

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.config.identity_hashing import (
    current_identity_keyring,
    identity_keyring_snapshot,
)
from endoreg_db.utils.hashs import (
    get_enrolled_examiner_fingerprint,
    get_examiner_hash,
    get_identity_hash,
    get_patient_examination_hash,
    get_patient_identity_fingerprint,
)
from endoreg_db.utils.hashs import get_identity_salt_fingerprint as salt_fingerprint
from endoreg_db.utils.hashs import get_legacy_identity_hash as legacy_hash
from endoreg_db.utils.structured_logging import emit_structured_event, hash_identifier

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from endoreg_db.models.administration.center.center import Center
    from endoreg_db.models.administration.person.patient.patient import Patient
    from endoreg_db.models.medical.patient.patient_examination import PatientExamination
    from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta

P = ParamSpec("P")
R = TypeVar("R")


class IdentityReviewRequired(ValueError):
    """Existing identity evidence must be reviewed before processing can resume."""


class ExaminerIdentityReviewRequired(IdentityReviewRequired):
    """Examiner evidence is inconsistent with the proposed assignment."""


class IdentityEvidenceIncomplete(IdentityReviewRequired):
    """Evidence is missing, not contradictory, so a group cannot be rehashed yet.

    Explicit migration still rejects the group. Ordinary saves may keep the
    authenticated stored generation and retry rotation on a later save.
    """


class IdentitySource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)
    dob: date
    examination_date: date | None = None

    @field_validator("first_name", "last_name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if value.strip().casefold() in {"", "unknown", "none", "null", "n/a", "-"}:
            raise ValueError("Identity source requires a non-placeholder name")
        return value

    @field_validator("dob")
    @classmethod
    def validate_dob(cls, value: date) -> date:
        if value == date(1900, 1, 1):
            raise ValueError("Identity source requires a non-placeholder birth date")
        return value


class ReviewedIdentity(IdentitySource):
    sensitive_meta_id: int = Field(gt=0)
    reviewed_by: str = Field(min_length=1)
    review_reference: str = Field(min_length=1)


def identity_rotation_transaction(function: Callable[P, R]) -> Callable[P, R]:
    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with transaction.atomic():
            # Serialize salt-aware resolution and rotation across worker processes.
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(%s, %s)", [20260921, 2]
                    )
            ring = current_identity_keyring()
            token = identity_keyring_snapshot.set(ring)
            try:
                return function(*args, **kwargs)
            finally:
                identity_keyring_snapshot.reset(token)

    return wrapped


def identity_fingerprint(
    source: IdentitySource, center_identifier: str | int, salt: bytes | None = None
) -> str:
    """Calculate the modern deterministic HMAC fingerprint for a patient."""
    return get_patient_identity_fingerprint(
        source.first_name,
        source.last_name,
        source.dob,
        str(center_identifier),
        salt=salt,
    )


def require_identity_center(center: Center) -> None:
    """Bind managed center salts to their immutable source-center identifier."""
    ring = current_identity_keyring()
    if (
        ring is not None
        and ring.center_id is not None
        and ring.center_id != center.center_key
    ):
        raise ValueError("Identity salt keyring does not belong to this center")


def calculate_legacy_hash(
    source: IdentitySource,
    center_name: str,
    salt: bytes,
    *,
    examination: bool = False,
) -> str:
    """Compute historical demographic hash using the center display name."""
    return legacy_hash(
        source.first_name,
        source.last_name,
        source.dob,
        center_name,
        source.examination_date if examination else None,
        salt,
    )


def calculate_modern_patient_hash(
    source: IdentitySource,
    center_key: str,
    salt: bytes,
) -> str:
    """Compute the collision-safe HMAC identity hash using the center key."""
    return identity_fingerprint(source, center_key, salt=salt)


def patient_reader_candidates(
    source: IdentitySource,
    center_name: str,
    center_key: str,
    readers: tuple[bytes, ...],
    *,
    legacy_inventory: bool = False,
) -> list[tuple[str, int, bool]]:
    return native.identity_reader_candidates(
        [
            (
                calculate_legacy_hash(source, center_name, salt),
                calculate_modern_patient_hash(source, center_key, salt),
            )
            for salt in readers
        ],
        legacy_inventory,
    )


def calculate_modern_examination_hash(
    source: IdentitySource, center_key: str, salt: bytes
) -> str:
    if source.examination_date is None:
        raise ValueError("Linked examination requires a valid original date")
    return get_patient_examination_hash(
        source.first_name,
        source.last_name,
        source.dob,
        examination_date=source.examination_date,
        center_key=center_key,
        salt=salt,
    )


def _source(
    row: SensitiveMeta, reviewed: dict[int, ReviewedIdentity]
) -> IdentitySource:
    pk: object = row.pk
    supplied = reviewed.get(pk) if isinstance(pk, int) else None
    if supplied is not None:
        return supplied
    if row.direct_identifiers_cleared_at is not None:
        raise IdentityEvidenceIncomplete(
            "Erased identity requires a reviewed source mapping"
        )
    first: object = row.patient_first_name
    last: object = row.patient_last_name
    dob: object = row.patient_dob
    exam: object = row.examination_date
    if isinstance(dob, datetime):
        dob = (
            timezone.localdate(dob, timezone.get_default_timezone())
            if timezone.is_aware(dob)
            else dob.date()
        )
    if (
        not isinstance(first, str)
        or not isinstance(last, str)
        or not isinstance(dob, date)
    ):
        raise IdentityEvidenceIncomplete("Incomplete source identity requires review")
    if (
        first.strip().casefold() in {"", "unknown", "none", "null", "n/a", "-"}
        or last.strip().casefold() in {"", "unknown", "none", "null", "n/a", "-"}
        or dob == date(1900, 1, 1)
    ):
        raise IdentityEvidenceIncomplete("Placeholder identity cannot be migrated")
    if exam is not None and not isinstance(exam, date):
        raise ValueError("Invalid examination date")
    return IdentitySource(
        first_name=first,
        last_name=last,
        dob=dob,
        examination_date=exam,
    )


def legacy_source_matches_ring(instance: SensitiveMeta) -> bool:
    ring = current_identity_keyring()
    if ring is None or instance.center is None:
        return False
    source = _source(instance, {})
    return any(
        instance.patient_hash == digest
        for digest, _, _ in patient_reader_candidates(
            source, instance.center.name, instance.center.center_key, ring.readers
        )
    )


def matches_patient_fingerprint(
    fingerprint: str,
    source: IdentitySource,
    center: Center,
    salt: bytes,
    stored_hash: str,
) -> bool:
    if fingerprint in {
        identity_fingerprint(source, center.center_key, salt),
        identity_fingerprint(source, center.pk, salt),
    }:
        return True
    if stored_hash != calculate_legacy_hash(source, center.name, salt):
        return False
    # The original v1 writer encoded the center PK as a JSON number and
    # preserved names verbatim. Keep this representation read-only.
    payload = json.dumps(
        [
            "patient-identity-v1",
            source.first_name,
            source.last_name,
            source.dob.isoformat(),
            center.pk,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    return fingerprint == get_identity_hash(payload, salt=salt)


def _validate_group_identity(
    row: SensitiveMeta,
    item: IdentitySource,
    source: IdentitySource,
    *,
    patient: Patient,
    center: Center,
    old_salt: bytes,
    active_salt: bytes,
    new_hash: str,
) -> None:
    old_hash = str(patient.patient_hash)
    if (
        row.center_id != center.pk
        or row.patient_hash != old_hash
        or row.pseudo_patient_id != patient.pk
        or row.external_id is not None
    ):
        raise IdentityReviewRequired("Identity links or ownership are inconsistent")

    if not any(
        old_hash == digest
        for digest, _, _ in patient_reader_candidates(
            item, center.name, center.center_key, (old_salt,)
        )
    ):
        raise IdentityReviewRequired(
            "Legacy identity collision or incompatible source mapping"
        )

    expected_new_hash = calculate_modern_patient_hash(
        item, center.center_key, active_salt
    )
    if expected_new_hash != new_hash or (
        identity_fingerprint(item, center.center_key, active_salt)
        != identity_fingerprint(source, center.center_key, active_salt)
    ):
        raise IdentityReviewRequired(
            "Identity collision or incompatible source mapping"
        )

    if (
        row.identity_salt_fingerprint
        and row.identity_salt_fingerprint != salt_fingerprint(old_salt)
    ) or (
        row.identity_fingerprint
        and not matches_patient_fingerprint(
            row.identity_fingerprint, item, center, old_salt, old_hash
        )
    ):
        raise IdentityReviewRequired(
            "Persisted identity evidence does not authenticate the source mapping"
        )


def _prepare_group_identity_updates(
    rows: list[SensitiveMeta],
    source: IdentitySource,
    *,
    patient: Patient,
    center: Center,
    old_salt: bytes,
    active_salt: bytes,
    read_salts: tuple[bytes, ...],
    evidence: dict[int, ReviewedIdentity],
    new_hash: str,
) -> tuple[list[tuple[SensitiveMeta, IdentitySource, str | None]], dict[int, str]]:
    updates: list[tuple[SensitiveMeta, IdentitySource, str | None]] = []
    examinations: dict[int, str] = {}
    for row in rows:
        item = _source(row, evidence)
        _validate_group_identity(
            row,
            item,
            source,
            patient=patient,
            center=center,
            old_salt=old_salt,
            active_salt=active_salt,
            new_hash=new_hash,
        )
        new_exam: str | None = None
        if row.examination_hash:
            if item.examination_date is None or row.pseudo_examination_id is None:
                raise IdentityEvidenceIncomplete(
                    "Examination identity requires complete source evidence"
                )
            if not any(
                row.examination_hash
                in {
                    calculate_legacy_hash(item, center.name, salt, examination=True),
                    calculate_modern_examination_hash(item, center.center_key, salt),
                }
                for salt in read_salts
            ):
                raise IdentityReviewRequired(
                    "Examination identity requires complete compatible source evidence"
                )
            new_exam = calculate_modern_examination_hash(
                item, center.center_key, active_salt
            )
            exam_id = int(row.pseudo_examination_id)
            if exam_id in examinations and examinations[exam_id] != new_exam:
                raise IdentityReviewRequired("Conflicting examination mappings")
            examinations[exam_id] = new_exam
        updates.append((row, item, new_exam))
    return updates, examinations


def _validate_group_examinations(
    patient: Patient,
    updates: list[tuple[SensitiveMeta, IdentitySource, str | None]],
    examinations: dict[int, str],
) -> list[PatientExamination]:
    from endoreg_db.models.medical.patient.patient_examination import PatientExamination

    linked_exams = list(
        PatientExamination.objects.select_related(None)
        .select_for_update(of=("self",))
        .filter(patient_id=patient.pk)
    )
    linked_ids = {int(exam.pk) for exam in linked_exams}
    if not set(examinations) <= linked_ids:
        raise IdentityReviewRequired("Examination link belongs to another patient")
    if linked_ids != set(examinations):
        raise IdentityEvidenceIncomplete(
            "Every linked examination requires migration source evidence"
        )
    for exam in linked_exams:
        if not any(
            row.pseudo_examination_id == exam.pk and row.examination_hash == exam.hash
            for row, _, _ in updates
        ):
            raise IdentityReviewRequired(
                "Examination link does not match its persisted identity"
            )
        if (
            PatientExamination.objects.filter(hash=examinations[int(exam.pk)])
            .exclude(pk=exam.pk)
            .exists()
        ):
            raise IdentityReviewRequired(
                "New examination hash conflicts with an existing identity"
            )
    return linked_exams


def _refresh_rotated_identity(
    instance: SensitiveMeta,
    source: IdentitySource,
    center: Center,
    active_salt: bytes,
    new_hash: str,
    updates: list[tuple[SensitiveMeta, IdentitySource, str | None]],
) -> None:
    if instance.pk and any(row.pk == instance.pk for row, _, _ in updates):
        instance.patient_hash = new_hash
        instance.identity_salt_fingerprint = salt_fingerprint(active_salt)
        instance.identity_fingerprint = identity_fingerprint(
            source, center.center_key, active_salt
        )
        instance.examination_hash = (
            calculate_modern_examination_hash(source, center.center_key, active_salt)
            if instance.examination_hash
            else None
        )


def _locked_identity_match(candidates: dict[str, bytes]) -> Patient | None:
    from endoreg_db.models.administration.person.patient.patient import Patient

    matches = list(
        Patient.objects.select_for_update().filter(patient_hash__in=candidates.keys())
    )
    if len(matches) > 1:
        raise IdentityReviewRequired(
            "Salt generations resolve to different patients; explicit collision review required"
        )
    return matches[0] if matches else None


def _audit_rotated_group(
    evidence: dict[int, ReviewedIdentity],
    updates: list[tuple[SensitiveMeta, IdentitySource, str | None]],
) -> None:
    changed_ids: set[int] = (
        {int(row.pk) for row, _, _ in updates} if evidence else set()
    )
    reviewed_refs = [
        hash_identifier(item.review_reference)
        for item in evidence.values()
        if item.sensitive_meta_id in changed_ids
    ]
    changed_rows = len(updates)
    transaction.on_commit(
        lambda: emit_structured_event(
            logger,
            "identity_salt_rotation_committed",
            metadata_rows=changed_rows,
            review_references=[*reviewed_refs],
        )
    )


@identity_rotation_transaction
def migrate_identity_group(
    instance: SensitiveMeta,
    *,
    reviewed: dict[int, ReviewedIdentity] | None = None,
    apply: bool = True,
) -> int:
    """Migrate the whole linked patient group or reject it before any writes."""
    from endoreg_db.models.administration.person.patient.patient import Patient
    from endoreg_db.models.medical.patient.patient_examination import PatientExamination
    from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
    from endoreg_db.services.patient_identity.hash_aliases import (
        record_patient_hash_alias,
        resolve_patient_hash,
    )

    ring = current_identity_keyring()
    if instance.center is not None:
        require_identity_center(instance.center)
    if ring is None or not ring.retiring or instance.external_id is not None:
        return 0
    if instance.identity_salt_fingerprint == salt_fingerprint(ring.active):
        return 0

    evidence = reviewed or {}
    source = _source(instance, evidence)
    center = instance.center
    if center is None:
        raise ValueError("Identity rotation requires a persisted center")

    readers = ring.readers
    candidates = {
        digest: readers[index]
        for digest, index, _ in patient_reader_candidates(
            source, center.name, center.center_key, readers
        )
    }

    patient = _locked_identity_match(candidates)
    if patient is None:
        return 0
    if patient.center_id != center.pk:
        raise IdentityReviewRequired("Salt rotation cannot cross center ownership")

    old_hash = str(patient.patient_hash)
    old_salt = candidates[old_hash]
    target_modern_hash = calculate_modern_patient_hash(
        source, center.center_key, ring.active
    )

    # If already fully migrated to active HMAC, nothing to do
    if old_salt == ring.active and old_hash == target_modern_hash:
        return 0

    rows = list(
        SensitiveMeta.objects.select_for_update(of=("self",))
        .filter(Q(patient_hash=old_hash) | Q(pseudo_patient_id=patient.pk))
        .select_related("center")
    )
    if not rows:
        raise IdentityEvidenceIncomplete(
            "Patient identity has no source metadata for migration"
        )

    new_hash = target_modern_hash
    prior_owner = resolve_patient_hash(center=center, patient_hash=new_hash)
    if prior_owner is not None and prior_owner.pk != patient.pk:
        raise IdentityReviewRequired(
            "New patient hash conflicts with a retained historical identity"
        )

    updates, examinations = _prepare_group_identity_updates(
        rows,
        source,
        patient=patient,
        center=center,
        old_salt=old_salt,
        active_salt=ring.active,
        read_salts=ring.readers,
        evidence=evidence,
        new_hash=new_hash,
    )
    linked_exams = _validate_group_examinations(patient, updates, examinations)

    if apply:
        record_patient_hash_alias(
            patient=patient,
            center=center,
            patient_hash=old_hash,
            salt_fingerprint=salt_fingerprint(old_salt),
        )
        Patient.objects.filter(pk=patient.pk, patient_hash=old_hash).update(
            patient_hash=new_hash
        )
        for exam in linked_exams:
            PatientExamination.objects.filter(pk=exam.pk).update(
                hash=examinations[int(exam.pk)]
            )
        for row, item, new_exam in updates:
            SensitiveMeta.objects.filter(pk=row.pk).update(
                patient_hash=new_hash,
                examination_hash=new_exam,
                identity_fingerprint=identity_fingerprint(
                    item, center.center_key, ring.active
                ),
                identity_salt_fingerprint=salt_fingerprint(ring.active),
            )
        _refresh_rotated_identity(
            instance, source, center, ring.active, new_hash, updates
        )
        _audit_rotated_group(evidence, updates)
    return len(updates)


def _examiner_fingerprint(
    first: str, last: str, center_identifier: str | int, salt: bytes
) -> str:
    return get_enrolled_examiner_fingerprint(
        first, last, str(center_identifier), salt=salt
    )


def examiner_identity_fields(
    first: str, last: str, center_identifier: str | int
) -> dict[str, str]:
    from endoreg_db.utils.hashs import get_identity_salt

    salt = get_identity_salt().encode("utf-8")
    return {
        "identity_salt_fingerprint": salt_fingerprint(salt),
        "identity_fingerprint": _examiner_fingerprint(
            first, last, center_identifier, salt
        ),
    }


def examiner_reader_candidates(
    first_name: str, last_name: str, center: Center, readers: tuple[bytes, ...]
) -> list[tuple[str, int, bool]]:
    return native.identity_reader_candidates(
        [
            (
                legacy_hash(
                    first_name,
                    last_name,
                    None,
                    center.name,
                    None,
                    salt,
                    double_hash=False,
                ),
                get_examiner_hash(
                    first_name, last_name, center_key=center.center_key, salt=salt
                ),
            )
            for salt in readers
        ],
        False,
    )


def _examiner_hash_candidates(
    first_name: str, last_name: str, center: Center, salts: tuple[bytes, ...]
) -> dict[str, bytes]:
    return {
        digest: salts[index]
        for digest, index, _ in examiner_reader_candidates(
            first_name, last_name, center, salts
        )
    }


@identity_rotation_transaction
def rotate_examiner_match(
    *,
    first_name: str,
    last_name: str,
    center_name: str,
    center_id: int,
    active_hash: str,
) -> None:
    """Keep examiner primary keys stable when an original name is observed again."""
    from endoreg_db.models.administration.center.center import Center
    from endoreg_db.models.administration.person.examiner.examiner import Examiner

    ring = current_identity_keyring()
    if ring is None:
        return

    center = Center.objects.get(pk=center_id)
    require_identity_center(center)

    hashes = _examiner_hash_candidates(first_name, last_name, center, ring.readers)
    matches = list(Examiner.objects.select_for_update().filter(hash__in=hashes))
    if len(matches) > 1 or any(row.center_id != center_id for row in matches):
        raise ExaminerIdentityReviewRequired(
            "Examiner salt rotation requires collision/ownership review"
        )
    if matches:
        row = matches[0]
        old_salt = hashes[row.hash]
        if (
            row.identity_salt_fingerprint
            and row.identity_salt_fingerprint != salt_fingerprint(old_salt)
        ):
            raise ExaminerIdentityReviewRequired(
                "Examiner salt generation conflicts with persisted evidence"
            )
        expected_candidates = {
            _examiner_fingerprint(first_name, last_name, center.center_key, old_salt),
            _examiner_fingerprint(first_name, last_name, center_id, old_salt),
        }
        if (
            row.identity_fingerprint
            and row.identity_fingerprint not in expected_candidates
        ):
            raise ExaminerIdentityReviewRequired(
                "Ambiguous examiner identity requires explicit review"
            )
        Examiner.objects.filter(pk=row.pk).update(
            hash=active_hash,
            **examiner_identity_fields(first_name, last_name, center.center_key),
        )


class ReviewedExaminer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    examiner_id: int = Field(gt=0)
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)
    review_reference: str = Field(min_length=1)


@identity_rotation_transaction
def migrate_reviewed_examiner(source: ReviewedExaminer, *, apply: bool) -> None:
    from endoreg_db.models.administration.person.examiner.examiner import Examiner

    ring = current_identity_keyring()
    if ring is None:
        raise ValueError("Examiner migration requires an identity keyring")
    row = (
        Examiner.objects.select_for_update(of=("self",))
        .select_related("center")
        .get(pk=source.examiner_id)
    )
    if row.center is None:
        raise ValueError("Examiner migration requires center ownership")
    require_identity_center(row.center)

    hashes = _examiner_hash_candidates(
        source.first_name, source.last_name, row.center, ring.readers
    )
    if row.hash not in hashes:
        raise ValueError("Reviewed examiner source does not match the existing hash")
    if (
        row.identity_salt_fingerprint
        and row.identity_salt_fingerprint != salt_fingerprint(hashes[row.hash])
    ):
        raise ValueError(
            "Reviewed examiner salt generation conflicts with persisted evidence"
        )
    expected_fingerprints = {
        _examiner_fingerprint(
            source.first_name, source.last_name, row.center.center_key, hashes[row.hash]
        ),
        _examiner_fingerprint(
            source.first_name, source.last_name, int(row.center.pk), hashes[row.hash]
        ),
    }
    if (
        row.identity_fingerprint
        and row.identity_fingerprint not in expected_fingerprints
    ):
        raise ValueError("Reviewed examiner source conflicts with persisted evidence")
    active_hash = get_examiner_hash(
        source.first_name,
        source.last_name,
        center_key=row.center.center_key,
        salt=ring.active,
    )
    if Examiner.objects.filter(hash=active_hash).exclude(pk=row.pk).exists():
        raise ValueError("New examiner hash conflicts with an existing identity")
    if apply:
        Examiner.objects.filter(pk=row.pk).update(
            hash=active_hash,
            **examiner_identity_fields(
                source.first_name, source.last_name, row.center.center_key
            ),
        )
