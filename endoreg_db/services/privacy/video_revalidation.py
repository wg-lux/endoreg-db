"""Review the published generation without reconstructing an erased identity."""

from __future__ import annotations

from typing import Literal, cast
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from django.db import models, transaction
from lx_dtypes.models.contracts.json_types import JsonObject
from lx_dtypes.models.contracts.media_recovery import (
    VideoIdentityState,
    VideoRevalidationRequest,
)
from pydantic import ValidationError

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.state.video import VideoState
from endoreg_db.schemas.persisted_json import VideoIdentityPreservingReview
from endoreg_db.services.clinical_lifecycle.legacy_exemption import (
    has_legacy_identity_exemption,
)
from endoreg_db.services.clinical_lifecycle.persistence import apply_workflow_event
from endoreg_db.services.clinical_lifecycle.state_machine import (
    ClinicalLifecycleEvent,
    ClinicalRecordKind,
)
from endoreg_db.services.media.operation_gate import assert_video_not_transcoding
from endoreg_db.services.patient_identity.validated_media_identity import (
    commit_validated_media_identity,
    committed_video_examination,
)
from endoreg_db.services.privacy.quality_evaluation import (
    direct_identifier_erasure_complete,
)
from endoreg_db.services.video_storage.generation_cleanup import (
    cleanup_validated_raw_video,
)
from endoreg_db.utils.hashs import get_file_hash


class VideoRevalidationConflictError(ValueError):
    def __init__(
        self,
        code: Literal[
            "erased_identity_revalidation_unavailable",
            "processed_artifact_unavailable",
        ],
    ) -> None:
        self.code = code
        super().__init__(code)


def has_erased_video_identity(video: VideoFile) -> bool:
    meta = cast(SensitiveMeta | None, video.sensitive_meta)
    return meta is not None and meta.direct_identifiers_cleared_at is not None


def video_revalidation_identity_state(video: VideoFile) -> VideoIdentityState:
    meta = cast(SensitiveMeta | None, video.sensitive_meta)
    if meta is None or meta.direct_identifiers_cleared_at is None:
        return VideoIdentityState(
            native.classify_video_revalidation_identity(
                False, False, False, False, False
            )
        )
    return VideoIdentityState(
        native.classify_video_revalidation_identity(
            True,
            direct_identifier_erasure_complete(meta),
            meta.is_verified,
            committed_video_examination(video) is not None,
            has_legacy_identity_exemption(video.pk),
        )
    )


def _require_current_processed_artifact(video: VideoFile) -> str:
    if not video.processed_file or not video.processed_video_hash:
        raise VideoRevalidationConflictError("processed_artifact_unavailable")
    try:
        actual_hash = get_file_hash(video.processed_file)
    except (OSError, InvalidTag, RuntimeError, ValueError):
        raise VideoRevalidationConflictError("processed_artifact_unavailable") from None
    if actual_hash != video.processed_video_hash:
        raise VideoRevalidationConflictError("processed_artifact_unavailable")
    return actual_hash


def revalidate_erased_video(
    *,
    video: VideoFile,
    command: VideoRevalidationRequest,
    actor: models.Model,
) -> None:
    """Caller owns the video row lock and the identity-rotation transaction."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Erased video review requires an atomic transaction")
    if video.sensitive_meta_id is not None:
        video.sensitive_meta = SensitiveMeta.objects.select_for_update().get(
            pk=video.sensitive_meta_id
        )
    if (
        video_revalidation_identity_state(video)
        is not VideoIdentityState.ERASED_COMMITTED
    ):
        raise VideoRevalidationConflictError("erased_identity_revalidation_unavailable")
    assert_video_not_transcoding(video.pk)
    state = cast(VideoState | None, video.state)
    if state is None:
        raise VideoRevalidationConflictError("erased_identity_revalidation_unavailable")
    review = VideoIdentityPreservingReview(
        processed_file_sha256=_require_current_processed_artifact(video),
        review=command,
    )
    if state.anonymization_validated:
        try:
            previous = VideoIdentityPreservingReview.model_validate(
                (video.meta or {}).get("identity_preserving_review")
            )
        except ValidationError:
            previous = None
        if previous == review:
            return
        raise VideoRevalidationConflictError("erased_identity_revalidation_unavailable")
    apply_workflow_event(
        kind=ClinicalRecordKind.VIDEO,
        record_id=video.pk,
        event=ClinicalLifecycleEvent.IDENTITY_PRESERVING_REVALIDATION,
        idempotency_key=uuid4().hex,
        actor=actor,
    )
    commit_validated_media_identity(
        media_type="video",
        media_obj=video,
        user=actor,
        source=ClinicalLifecycleEvent.IDENTITY_PRESERVING_REVALIDATION.value,
        preserve_committed_links=True,
    )
    video.meta = {
        **(video.meta or {}),
        "identity_preserving_review": cast(
            JsonObject, review.model_dump(mode="json", exclude_none=True)
        ),
    }
    video.save(update_fields=["meta", "date_modified"])
    state.mark_anonymization_validated()
    transaction.on_commit(
        lambda: cleanup_validated_raw_video(video.pk, apply=True), robust=True
    )
