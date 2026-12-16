"""Resolve returning source identities without restoring erased demographics."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.db.models import Q

from endoreg_db.config.identity_hashing import current_identity_keyring
from endoreg_db.services.patient_identity.hash_aliases import resolve_patient_hash
from endoreg_db.services.secret_rotation.identity import (
    IdentityReviewRequired,
    IdentitySource,
    matches_patient_fingerprint,
    patient_reader_candidates,
    identity_fingerprint,
    legacy_hash,
    require_identity_center,
    salt_fingerprint,
)
from endoreg_db.utils.hashs import get_patient_examination_hash
from endoreg_db.utils.structured_logging import emit_structured_event, hash_identifier

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from endoreg_db.models.administration.center.center import Center
    from endoreg_db.models.administration.person.patient.patient import Patient
    from endoreg_db.config.secret_keyring import SecretKeyring
    from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta


def _match_historical_examination(
    instance: SensitiveMeta,
    source: IdentitySource,
    patient: Patient,
    center: Center,
    ring: SecretKeyring,
) -> None:
    from endoreg_db.models.medical.patient.patient_examination import PatientExamination

    if source.examination_date is not None:
        exam_hashes = [
            legacy_hash(
                source.first_name,
                source.last_name,
                source.dob,
                center.name,
                source.examination_date,
                value,
            )
            for value in ring.readers
        ]
        exam_hashes.extend(
            get_patient_examination_hash(
                source.first_name,
                source.last_name,
                source.dob,
                examination_date=source.examination_date,
                center_key=center.center_key,
                salt=value,
            )
            for value in ring.readers
        )
        examinations = list(
            PatientExamination.objects.select_for_update(of=("self",)).filter(
                hash__in=exam_hashes
            )
        )
        if len(examinations) > 1 or any(
            exam.patient_id != patient.pk for exam in examinations
        ):
            raise IdentityReviewRequired(
                "Historical examination identity requires explicit review"
            )
        if examinations:
            instance.examination_hash = examinations[0].hash


def _validate_historical_links(
    rows: list[SensitiveMeta],
    patient: Patient,
    center: Center,
    source: IdentitySource,
    salt: bytes,
) -> None:
    from endoreg_db.models.medical.patient.patient_examination import PatientExamination

    for row in rows:
        if (
            row.center_id != center.pk
            or row.pseudo_patient_id != patient.pk
            or row.patient_hash != patient.patient_hash
            or row.external_id is not None
        ):
            raise IdentityReviewRequired(
                "Historical identity links or ownership are inconsistent"
            )
        if (
            not row.identity_fingerprint
            or not matches_patient_fingerprint(
                row.identity_fingerprint,
                source,
                center,
                salt,
                str(patient.patient_hash),
            )
            or row.identity_salt_fingerprint != salt_fingerprint(salt)
        ):
            raise IdentityReviewRequired(
                "Historical identity evidence requires explicit review"
            )
        if row.pseudo_examination_id is not None:
            if not PatientExamination.objects.filter(
                pk=row.pseudo_examination_id,
                patient_id=patient.pk,
                hash=row.examination_hash,
            ).exists():
                raise IdentityReviewRequired(
                    "Historical examination links are inconsistent"
                )
        elif row.examination_hash:
            raise IdentityReviewRequired(
                "Historical examination links are inconsistent"
            )


def _group_fingerprint(rows: list[SensitiveMeta], default: str) -> str:
    """Keep the group's stored encoding so later equality checks stay exact."""
    return next(
        (row.identity_fingerprint for row in rows if row.identity_fingerprint), default
    )


def retain_unrotated_identity(instance: SensitiveMeta, source: IdentitySource) -> bytes:
    """Keep an authenticated stored generation when group rotation lacks evidence.

    Missing metadata for one linked examination must not block clinical work on
    this record. No existing row is rewritten; a later save retries rotation.
    Contradictory links or fingerprints still require explicit review.
    """
    from endoreg_db.models.administration.person.patient.patient import Patient
    from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta

    ring = current_identity_keyring()
    center = instance.center
    if ring is None or center is None:
        raise IdentityReviewRequired("Retained identity requires a managed center")
    hashes = patient_reader_candidates(
        source, center.name, center.center_key, ring.readers
    )
    candidates = {digest: ring.readers[index] for digest, index, _ in hashes}
    modern = {digest for digest, _, is_modern in hashes if is_modern}
    patients = list(
        Patient.objects.select_for_update().filter(patient_hash__in=candidates)
    )
    _check_historical_aliases(center, candidates, patients)
    if len(patients) != 1 or patients[0].center_id != center.pk:
        raise IdentityReviewRequired("Retained identity does not resolve uniquely")
    patient = patients[0]
    stored_hash = str(patient.patient_hash)
    salt = candidates[stored_hash]
    rows = list(
        SensitiveMeta.objects.select_for_update(of=("self",)).filter(
            Q(patient_hash=stored_hash) | Q(pseudo_patient_id=patient.pk)
        )
    )
    # Legacy concatenation is ambiguous without at least one source row.
    if not rows and stored_hash not in modern:
        raise IdentityReviewRequired("Retained legacy identity has no source evidence")
    for row in rows:
        if (
            row.center_id != center.pk
            or row.pseudo_patient_id != patient.pk
            or row.patient_hash != stored_hash
            or row.external_id is not None
        ):
            raise IdentityReviewRequired("Retained identity links are inconsistent")
        if (
            row.identity_salt_fingerprint
            and row.identity_salt_fingerprint != salt_fingerprint(salt)
        ) or (
            row.identity_fingerprint
            and not matches_patient_fingerprint(
                row.identity_fingerprint, source, center, salt, stored_hash
            )
        ):
            raise IdentityReviewRequired("Retained identity evidence is contradictory")
    _match_historical_examination(instance, source, patient, center, ring)
    instance.patient_hash = stored_hash
    instance.identity_fingerprint = _group_fingerprint(
        rows, identity_fingerprint(source, center.center_key, salt)
    )
    emit_structured_event(
        logger,
        "identity_salt_rotation_deferred",
        level=logging.WARNING,
        patient_id_sha256=hash_identifier(patient.pk),
        reason="incomplete_group_evidence",
    )
    return salt


def _check_historical_aliases(
    center: Center, candidates: dict[str, bytes], patients: list[Patient]
) -> None:
    for candidate in candidates:
        resolved = resolve_patient_hash(center=center, patient_hash=candidate)
        if resolved is not None and (
            resolved.patient_hash not in candidates
            or not any(patient.pk == resolved.pk for patient in patients)
        ):
            raise IdentityReviewRequired(
                "Historical alias requires complete generation evidence and explicit review"
            )


def resolve_historical_identity(
    instance: SensitiveMeta, source: IdentitySource
) -> bytes | None:
    """Reuse an authenticated erased group; new examinations use the active salt.

    The caller holds the identity rotation transaction and keyring snapshot.
    Missing historical examination dates prevent whole-group rehashing, but do
    not prevent matching a returning patient using preserved keyed evidence.
    This operation never restores identifiers or rewrites historical rows.
    """
    from endoreg_db.models.administration.person.patient.patient import Patient
    from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta

    ring = current_identity_keyring()
    center = instance.center
    if center is None or instance.external_id is not None:
        return None
    if ring is None:
        resolved = resolve_patient_hash(
            center=center, patient_hash=str(instance.patient_hash)
        )
        if resolved is not None and resolved.patient_hash != instance.patient_hash:
            raise IdentityReviewRequired(
                "Historical alias requires configured generation evidence and explicit review"
            )
        return None
    require_identity_center(center)
    readers = ring.readers
    hashes = patient_reader_candidates(source, center.name, center.center_key, readers)
    candidates = {
        digest: readers[index] for digest, index, modern in hashes if not modern
    }
    modern_candidates = {
        digest: readers[index] for digest, index, modern in hashes if modern
    }
    candidates.update(modern_candidates)
    patients = list(
        Patient.objects.select_for_update().filter(patient_hash__in=candidates)
    )
    _check_historical_aliases(center, candidates, patients)
    if len(patients) > 1:
        raise IdentityReviewRequired(
            "Salt generations resolve to different patients; explicit review required"
        )
    if not patients:
        return None
    patient = patients[0]
    if patient.center_id != center.pk:
        raise IdentityReviewRequired(
            "Historical identity cannot cross center ownership"
        )
    rows = list(
        SensitiveMeta.objects.select_for_update(of=("self",)).filter(
            Q(patient_hash=patient.patient_hash) | Q(pseudo_patient_id=patient.pk)
        )
    )
    if not any(row.direct_identifiers_cleared_at is not None for row in rows):
        return None
    salt = candidates[str(patient.patient_hash)]
    _validate_historical_links(rows, patient, center, source, salt)
    _match_historical_examination(instance, source, patient, center, ring)
    instance.patient_hash = patient.patient_hash
    instance.identity_fingerprint = _group_fingerprint(
        rows, identity_fingerprint(source, center.center_key, salt)
    )
    return salt
