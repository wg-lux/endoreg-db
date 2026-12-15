from __future__ import annotations

from typing import Literal, Protocol, cast
import json
from endoreg_db.utils.hashs import get_bytes_hash

from django.db import models, transaction
from pydantic import ValidationError

from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.services.cases.auto_resolution import (
    AutoCaseResolutionResult,
    auto_resolve_media_case,
)
from lx_dtypes.models.contracts.validated_identity import (
    ValidatedIdentityPayload,
    dump_validated_identity_payload,
)
from lx_dtypes.models.contracts.json_types import JsonObject


MediaType = Literal["video", "pdf"]


class _SensitiveMetaIdentityContract(Protocol):
    pk: int
    patient_hash: str | None
    examination_hash: str | None
    pseudo_patient_id: int | None
    pseudo_examination_id: int | None


class _PatientExaminationIdentityContract(Protocol):
    pk: int
    patient_id: int | None


def _canonical_payload_hash(payload: JsonObject) -> str:
    return get_bytes_hash(
        json.dumps(payload, default=str, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    )


def committed_video_examination(video: VideoFile) -> PatientExamination | None:
    """Resolve the current links only if they match the latest identity commit."""
    meta = cast(SensitiveMeta | None, video.sensitive_meta)
    examination = cast(PatientExamination | None, video.examination)
    if (
        meta is None
        or examination is None
        or video.patient_id is None
        or meta.center_id != video.center_id
        or examination.patient_id != video.patient_id
        or examination.patient.center_id != video.center_id
        or meta.pseudo_patient_id is None
        or meta.pseudo_examination_id is None
        or not meta.patient_hash
        or not meta.examination_hash
    ):
        return None

    receipt = (
        AuditLedger.objects.filter(
            object_type="SensitiveMeta",
            object_pk=str(meta.pk),
            action="identity_committed",
            data__media_type="video",
            data__media_pk=str(video.pk),
        )
        .order_by("-ts", "-pk")
        .values_list("data", flat=True)
        .first()
    )
    if not isinstance(receipt, dict):
        return None
    payload = dict(cast(JsonObject, receipt))
    digest = payload.pop("payload_hash", None)
    try:
        identity = ValidatedIdentityPayload.model_validate(payload)
    except ValidationError:
        return None
    if (
        digest != _canonical_payload_hash(payload)
        or identity.sensitive_meta_id != meta.pk
        or identity.pseudo_patient_id != meta.pseudo_patient_id
        or identity.pseudo_examination_id != meta.pseudo_examination_id
        or identity.linked_patient_id != video.patient_id
        or identity.linked_patient_examination_id != examination.pk
        or identity.case_resolution_status != "linked"
    ):
        return None
    return examination


@transaction.atomic
def commit_validated_media_identity(
    *,
    media_type: MediaType,
    media_obj: RawPdfFile | VideoFile,
    user: models.Model | None = None,
    source: str,
    preserve_committed_links: bool = False,
) -> AutoCaseResolutionResult:
    """
    Resolve and append-only commit the validated non-PII identity for a media item.

    This must run after SensitiveMeta was updated from validated OCR/manual input
    and before cleartext fields are anonymized. The AuditLedger entry contains
    only hashes and ids; it deliberately does not store personal data.
    """
    sensitive_meta = cast(
        _SensitiveMetaIdentityContract | None, media_obj.sensitive_meta
    )
    if preserve_committed_links:
        examination = (
            committed_video_examination(media_obj)
            if isinstance(media_obj, VideoFile) and media_type == "video"
            else None
        )
        if examination is None or sensitive_meta is None:
            raise ValueError("The committed video identity no longer matches")
        resolution = AutoCaseResolutionResult(
            status="linked", patient_examination=examination, reason="already_linked"
        )
    else:
        resolution = auto_resolve_media_case(media_type=media_type, media_obj=media_obj)
        if sensitive_meta is None:
            return resolution
    patient_examination = resolution.patient_examination

    commit_payload = ValidatedIdentityPayload(
        source=source,
        media_type=media_type,
        media_pk=str(media_obj.pk),
        sensitive_meta_id=sensitive_meta.pk,
        patient_hash=sensitive_meta.patient_hash,
        examination_hash=sensitive_meta.examination_hash,
        pseudo_patient_id=sensitive_meta.pseudo_patient_id,
        pseudo_examination_id=sensitive_meta.pseudo_examination_id,
        linked_patient_id=(
            cast(_PatientExaminationIdentityContract, patient_examination).patient_id
            if patient_examination is not None
            else None
        ),
        linked_patient_examination_id=(
            patient_examination.pk if patient_examination is not None else None
        ),
        case_resolution_status=resolution.status,
        case_resolution_reason=resolution.reason,
        case_resolution_created=resolution.created,
    )
    commit_payload_data = dump_validated_identity_payload(commit_payload)
    commit_payload_data["payload_hash"] = _canonical_payload_hash(commit_payload_data)

    AuditLedger.append_identity_commit(
        user=user,
        object_type="SensitiveMeta",
        object_pk=str(sensitive_meta.pk),
        data=commit_payload_data,
    )
    return resolution
