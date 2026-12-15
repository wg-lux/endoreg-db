from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Protocol, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group, User
from django.core.files.base import ContentFile
from django.test import Client
from django.utils import timezone

from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.administration.person.user.portal_user_information import (
    PortalUserInfo,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.models.state.clinical_workflow import ClinicalWorkflowRecord
from endoreg_db.models.state.video import VideoState
from endoreg_db.schemas.sensitive_meta_verification import (
    SensitiveMetaVerificationCommand,
)
from endoreg_db.services.clinical_lifecycle.legacy_exemption import (
    LEGACY_IDENTITY_EXEMPTION_ACTION,
    LegacyIdentityExemptionPayload,
)
from endoreg_db.services.patient_identity.validated_media_identity import (
    commit_validated_media_identity,
)
from endoreg_db.services.patient_identity.verification import (
    update_sensitive_meta_verification,
)
from endoreg_db.services.privacy.quality_evaluation import (
    clear_sensitive_meta_direct_identifiers,
)
from endoreg_db.services.video_storage.generation_cleanup import (
    cleanup_validated_raw_video,
)
from endoreg_db.utils.hashs import get_bytes_hash
from tests.helpers.media_states import create_media_state

pytestmark = pytest.mark.django_db


class _ReviewGroups(Protocol):
    def add(self, *groups: Group) -> None: ...
    def remove(self, group: Group) -> None: ...


class _Reviewer(Protocol):
    groups: _ReviewGroups


@pytest.fixture
def erased_video() -> VideoFile:
    center = Center.objects.create(name=f"Review-{uuid4().hex}")
    meta = SensitiveMeta.objects.create(
        center=center,
        patient_first_name="Synthetic",
        patient_last_name="Reviewer",
        patient_dob=datetime(1990, 1, 1, tzinfo=UTC),
        examination_date=date(2026, 12, 1),
    )
    update_sensitive_meta_verification(
        sensitive_meta_id=meta.pk,
        command=SensitiveMetaVerificationCommand(
            dob_verified=True, names_verified=True
        ),
    )
    payload = b"synthetic authenticated published generation"
    video = VideoFile.objects.create(
        center=center,
        sensitive_meta=meta,
        state=create_media_state(
            VideoState, anonymized=True, sensitive_meta_processed=True
        ),
        raw_video_hash=get_bytes_hash(uuid4().bytes),
        processed_video_hash=get_bytes_hash(payload),
    )
    video.processed_file.save(f"{video.raw_video_hash}.mp4", ContentFile(payload))
    commit_validated_media_identity(
        media_type="video", media_obj=video, source="fixture"
    )
    meta.refresh_from_db()
    clear_sensitive_meta_direct_identifiers(meta)
    video.refresh_from_db()
    return video


@pytest.fixture
def reviewer(
    client: Client, erased_video: VideoFile, monkeypatch: pytest.MonkeyPatch
) -> User:
    user = User.objects.create_user(username="revalidation-reviewer")
    cast(_Reviewer, user).groups.add(
        Group.objects.get_or_create(name="anonymization:write")[0],
        Group.objects.get_or_create(name="patient:read")[0],
        Group.objects.get_or_create(name="data:write")[0],
    )
    PortalUserInfo.objects.create(user=user).centers.add(erased_video.center_id)
    client.force_login(user)
    monkeypatch.setattr("endoreg_db.authz.permissions.is_debug_mode", lambda: False)
    return user


def _url(video: VideoFile) -> str:
    return f"/api/media/videos/{video.pk}/revalidation/"


def test_erased_review_admits_without_rewriting_identity(
    client: Client, erased_video: VideoFile, reviewer: User
) -> None:
    video = erased_video
    meta = cast(SensitiveMeta, video.sensitive_meta)
    initial = SensitiveMeta.objects.filter(pk=meta.pk).values().get()
    links = video.patient_id, video.examination_id
    response = client.get(f"/api/media/videos/{video.pk}/sensitive-metadata/")
    assert response.status_code == 200
    assert response.json()["identity_state"] == "erased_committed"
    standard = client.post(
        f"/api/anonymization/{video.pk}/validate/",
        {"file_type": "video"},
        content_type="application/json",
    )
    assert standard.status_code == 409
    assert standard.json()["error_code"] == "erased_identity_requires_revalidation"
    body = {
        "no_more_names_confirmed": True,
        "validation_comment": "Synthetic review complete",
        "tags": ["reviewed"],
        "examination_date": "2026-12-01",
    }

    approved = client.post(_url(video), body, content_type="application/json")
    assert approved.status_code == 200, approved.content
    assert approved.json() == {"status": "validated", "video_id": video.pk}
    video.refresh_from_db()
    assert cast(VideoState, video.state).anonymization_validated
    assert (video.patient_id, video.examination_id) == links
    assert SensitiveMeta.objects.filter(pk=meta.pk).values().get() == initial
    assert (video.meta or {})["identity_preserving_review"] == {
        "processed_file_sha256": video.processed_video_hash,
        "review": body,
    }
    assert (
        ClinicalWorkflowRecord.objects.get(kind="video", record_id=video.pk).privacy
        == "raw_purged"
    )
    entries = AuditLedger.objects.filter(user=reviewer)
    assert entries.filter(action="identity_committed").exists()
    assert "Synthetic review complete" not in repr(
        list(entries.values_list("data", flat=True))
    )
    entry_count = entries.count()
    retry = client.post(_url(video), body, content_type="application/json")
    assert retry.status_code == 200
    assert retry.json() == approved.json()
    assert entries.count() == entry_count
    changed = client.post(
        _url(video),
        {**body, "validation_comment": "Different submitted review"},
        content_type="application/json",
    )
    assert changed.status_code == 409
    assert entries.count() == entry_count


@pytest.mark.parametrize(
    "body",
    [
        {"no_more_names_confirmed": False},
        {"no_more_names_confirmed": True, "patient_first_name": "Rejected"},
    ],
)
def test_dedicated_review_rejects_bad_confirmation_or_direct_identifiers(
    client: Client, erased_video: VideoFile, reviewer: User, body: dict[str, object]
) -> None:
    response = client.post(_url(erased_video), body, content_type="application/json")

    assert response.status_code == 400
    assert response.json()["error_code"] == "invalid_video_revalidation_request"
    erased_video.refresh_from_db()
    assert not cast(VideoState, erased_video.state).anonymization_validated
    assert not AuditLedger.objects.filter(user=reviewer).exists()


def test_review_does_not_use_legacy_exemption(
    client: Client, erased_video: VideoFile, reviewer: User
) -> None:
    exemption = LegacyIdentityExemptionPayload(
        cutoff=timezone.now(),
        state_created_at=timezone.now() - timedelta(days=1),
        actor=reviewer.get_username(),
        reason="Synthetic historical fixture",
    )
    AuditLedger.objects.create(
        object_type="VideoFile",
        object_pk=str(erased_video.pk),
        action=LEGACY_IDENTITY_EXEMPTION_ACTION,
        data=exemption.model_dump(mode="json"),
    )
    response = client.post(
        _url(erased_video),
        {"no_more_names_confirmed": True},
        content_type="application/json",
    )

    assert response.status_code == 409
    assert response.json()["error_code"] == "erased_identity_revalidation_unavailable"
    assert not ClinicalWorkflowRecord.objects.filter(
        kind="video", record_id=erased_video.pk
    ).exists()


def test_review_checks_current_artifact_digest(
    client: Client, erased_video: VideoFile, reviewer: User
) -> None:
    erased_video.processed_video_hash = get_bytes_hash(b"another generation")
    erased_video.save(update_fields=["processed_video_hash"])

    response = client.post(
        _url(erased_video),
        {"no_more_names_confirmed": True},
        content_type="application/json",
    )

    assert response.status_code == 409
    assert response.json()["error_code"] == "processed_artifact_unavailable"
    assert not AuditLedger.objects.filter(user=reviewer).exists()


def test_incomplete_erasure_returns_unavailable_without_residual_identity(
    client: Client, erased_video: VideoFile, reviewer: User
) -> None:
    # Simulate a legacy inconsistency that bypassed the modern metadata guard.
    SensitiveMeta.objects.filter(pk=erased_video.sensitive_meta_id).update(
        patient_first_name="SyntheticResidualIdentity"
    )
    response = client.get(f"/api/media/videos/{erased_video.pk}/sensitive-metadata/")

    assert response.status_code == 200
    assert response.json() == {
        "id": erased_video.sensitive_meta_id,
        "identity_state": "erased_unavailable",
    }


def test_review_enforces_role_and_center_scope(
    client: Client, erased_video: VideoFile, reviewer: User
) -> None:
    membership = PortalUserInfo.objects.get(user=reviewer)
    membership.centers.clear()
    body = {"no_more_names_confirmed": True}
    assert (
        client.post(
            _url(erased_video), body, content_type="application/json"
        ).status_code
        == 404
    )
    membership.centers.add(erased_video.center_id)
    cast(_Reviewer, reviewer).groups.remove(
        Group.objects.get(name="anonymization:write")
    )
    assert (
        client.post(
            _url(erased_video), body, content_type="application/json"
        ).status_code
        == 403
    )


def test_later_guarded_raw_cleanup_advances_revalidation_journal(
    client: Client,
    erased_video: VideoFile,
    reviewer: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = erased_video
    video.raw_file.save(f"{video.raw_video_hash}.mp4", ContentFile(b"synthetic raw"))
    assert (
        client.post(
            _url(video),
            {"no_more_names_confirmed": True},
            content_type="application/json",
        ).status_code
        == 200
    )
    assert (
        ClinicalWorkflowRecord.objects.get(kind="video", record_id=video.pk).privacy
        == "validated"
    )

    def blocked_cleanup(_video: VideoFile) -> list[str]:
        return ["missing_test_evidence"]

    def allowed_cleanup(_video: VideoFile) -> list[str]:
        return []

    monkeypatch.setattr(
        "endoreg_db.services.video_storage.workflow.raw_cleanup_blockers",
        blocked_cleanup,
    )
    assert cleanup_validated_raw_video(video.pk, apply=True) == (
        "missing_test_evidence",
    )
    assert (
        ClinicalWorkflowRecord.objects.get(kind="video", record_id=video.pk).privacy
        == "validated"
    )
    video.refresh_from_db()
    assert video.raw_file.name

    monkeypatch.setattr(
        "endoreg_db.services.video_storage.workflow.raw_cleanup_blockers",
        allowed_cleanup,
    )
    assert cleanup_validated_raw_video(video.pk, apply=True) == ()
    video.refresh_from_db()
    assert not video.raw_file.name
    assert (
        ClinicalWorkflowRecord.objects.get(kind="video", record_id=video.pk).privacy
        == "raw_purged"
    )
