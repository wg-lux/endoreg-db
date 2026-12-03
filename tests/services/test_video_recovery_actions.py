# pyright: reportPrivateUsage=false
from __future__ import annotations

from collections.abc import Callable
from typing import cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group, User
from django.db import transaction
from django.test import Client, TestCase
from django.utils import timezone
from lx_dtypes.models.contracts.video_reimport import VideoRecoveryReimportPayload

from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models import (
    Center,
    Patient,
    PatientExamination,
    SensitiveMeta,
    VideoFile,
    VideoState,
)
from endoreg_db.models.media.video.video_processing import VideoProcessingHistory
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.services.jobs.video_reimport_jobs import (
    _reset_reimport_state,
    _restore_detached_recovery_metadata,
    _retire_recovery_metadata,
    _run_video_reimport_job,
    dispatch_missing_processed_generation,
)
from endoreg_db.services.media.recovery.video_actions import (
    NOTICE_DISMISSED,
    RecoveryActionBlocked,
    delete_recovery_video,
    dismiss_hub_reimport_notice,
    dismiss_raw_reimport_notice,
    queue_recovery_video_reprocessing,
    visible_hub_reimport_notices,
    visible_raw_reimport_notices,
)
from endoreg_db.views.media.recovery_notice import _local_basename

pytestmark = pytest.mark.django_db


def test_missing_raw_notice_shows_basename_and_is_dismissed_per_reviewer(
    erased_video: VideoFile, monkeypatch: pytest.MonkeyPatch, client: Client
) -> None:
    erased_video.raw_file.name = "sensitive_videos/missing.mp4"
    erased_video.original_file_name = r"C:\device\original.mp4"
    monkeypatch.setattr(
        erased_video.raw_file.storage, "exists", set[str]().__contains__
    )
    erased_video.save(update_fields=["raw_file", "original_file_name"])
    reviewer = User.objects.create_user(username="raw-reviewer", is_staff=True)
    other = User.objects.create_user(username="raw-other")
    role, _ = Group.objects.get_or_create(name="maintenance:write")
    cast(Callable[[Group], None], getattr(getattr(reviewer, "groups"), "add"))(role)
    expected = {erased_video.pk: "original.mp4"}
    assert visible_raw_reimport_notices([erased_video], reviewer) == expected
    client.force_login(reviewer)
    overview = client.get("/api/anonymization/items/overview/")
    assert overview.status_code == 200
    row = next(item for item in overview.json() if item["id"] == erased_video.pk)
    assert row["raw_reimport_notice"] == {"original_filename": "original.mp4"}
    assert overview.headers["Cache-Control"] == "private, no-store"

    dismissed = client.post(
        f"/api/media/videos/{erased_video.pk}/recovery-notice/dismiss/",
        {"kind": "raw_reimport"},
        content_type="application/json",
    )
    assert dismissed.status_code == 204
    dismiss_raw_reimport_notice(erased_video, reviewer)
    assert visible_raw_reimport_notices([erased_video], reviewer) == {}
    assert visible_raw_reimport_notices([erased_video], other) == expected
    assert (
        AuditLedger.objects.filter(action=NOTICE_DISMISSED, user=reviewer).count() == 1
    )


def test_missing_processed_recovery_is_bounded_and_stale_work_is_refused(
    erased_video: VideoFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.services.jobs import video_reimport_jobs as reimport

    erased_video.raw_file.name = "sensitive_videos/recovery-source.mp4"
    erased_video.processed_file.name = "processed_videos_final/missing.mp4"
    erased_video.save(update_fields=["raw_file", "processed_file"])
    present = {erased_video.raw_file.name}
    monkeypatch.setattr(erased_video.raw_file.storage, "exists", present.__contains__)
    monkeypatch.setattr(
        erased_video.processed_file.storage, "exists", present.__contains__
    )
    monkeypatch.setattr(reimport, "get_video_reimport_job_mode", lambda: "celery")
    send = Mock()
    monkeypatch.setattr(reimport, "_enqueue_committed_recovery_reimport", send)
    with TestCase.captureOnCommitCallbacks(execute=True):
        queued = dispatch_missing_processed_generation(erased_video.pk)
        assert queued is not None and queued.history_id is not None
        assert queued.status == "queued"
        assert dispatch_missing_processed_generation(erased_video.pk) is None
    send.assert_called_once()

    present.add(erased_video.processed_file.name)
    assert not _run_video_reimport_job(erased_video.pk, history_id=queued.history_id)
    erased_video.refresh_from_db()
    assert erased_video.sensitive_meta_id is not None
    present.remove(erased_video.processed_file.name)
    assert dispatch_missing_processed_generation(erased_video.pk) is None


@pytest.fixture
def erased_video() -> VideoFile:
    center = Center.objects.create(name=f"recovery-{uuid4().hex}")
    patient = Patient.objects.create(
        center=center, first_name="Pseudo", last_name="Recovery", is_real_person=False
    )
    examination = PatientExamination.objects.create(patient=patient)
    metadata = SensitiveMeta.objects.create(
        center=center, pseudo_patient=patient, pseudo_examination=examination
    )
    SensitiveMeta.objects.filter(pk=metadata.pk).update(
        direct_identifiers_cleared_at=timezone.now()
    )
    return VideoFile.objects.create(
        center=center,
        raw_video_hash=uuid4().hex,
        patient=patient,
        examination=examination,
        sensitive_meta=metadata,
        state=VideoState.objects.create(),
    )


@pytest.mark.parametrize("shared", [False, True])
def test_recovery_deletion_retires_exclusive_erased_identity(
    erased_video: VideoFile, shared: bool
) -> None:
    video_id = erased_video.pk
    metadata_id = erased_video.sensitive_meta_id
    state_id = erased_video.state_id
    patient_id = erased_video.patient_id
    examination_id = erased_video.examination_id
    if shared:
        VideoFile.objects.create(
            center=erased_video.center,
            raw_video_hash=uuid4().hex,
            patient_id=patient_id,
            examination_id=examination_id,
        )
    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=video_id)
        delete_recovery_video(video)
    assert not VideoFile.objects.filter(pk=video_id).exists()
    assert not SensitiveMeta.objects.filter(pk=metadata_id).exists()
    assert not VideoState.objects.filter(pk=state_id).exists()
    assert PatientExamination.objects.filter(pk=examination_id).exists() is shared
    assert Patient.objects.filter(pk=patient_id).exists() is shared


def test_missing_canonical_path_blocks_before_any_delete(
    erased_video: VideoFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    erased_video.processed_file.name = "processed_videos_final/missing-abc.mp4"
    erased_video.save(update_fields=["processed_file"])
    guarded_delete = Mock()
    monkeypatch.setattr(VideoFile, "delete", guarded_delete)
    with pytest.raises(RecoveryActionBlocked, match="video_deletion_blocked"):
        delete_recovery_video(erased_video)
    guarded_delete.assert_not_called()
    assert SensitiveMeta.objects.filter(pk=erased_video.sensitive_meta_id).exists()


def test_recovery_retains_erasure_until_replacement_is_committed(
    erased_video: VideoFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.services.jobs import video_reimport_jobs as reimport

    def skip_specs(_video: VideoFile) -> None:
        pass

    monkeypatch.setattr(reimport, "initialize_video_file_specs", skip_specs)
    monkeypatch.setattr(reimport, "initialize_video_frames", skip_specs)
    metadata_id = erased_video.sensitive_meta_id
    assert metadata_id is not None
    config = VideoRecoveryReimportPayload(previous_sensitive_meta_id=metadata_id)

    _reset_reimport_state(erased_video, recovery=config)
    assert erased_video.sensitive_meta_id is None
    assert SensitiveMeta.objects.filter(pk=metadata_id).exists()
    _restore_detached_recovery_metadata(erased_video, config)
    erased_video.refresh_from_db()
    assert erased_video.sensitive_meta_id == metadata_id

    _reset_reimport_state(erased_video, recovery=config)
    replacement = SensitiveMeta.objects.create(center=erased_video.center)
    erased_video.sensitive_meta = replacement
    erased_video.save(update_fields=["sensitive_meta"])
    with transaction.atomic():
        _retire_recovery_metadata(erased_video, config)
    assert not SensitiveMeta.objects.filter(pk=metadata_id).exists()
    assert SensitiveMeta.objects.filter(pk=replacement.pk).exists()


def test_recovery_import_reserves_once_and_sends_only_after_commit(
    erased_video: VideoFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.services.jobs import video_reimport_jobs as reimport

    send = Mock()
    monkeypatch.setattr(
        reimport, "get_video_reimport_job_mode", Mock(return_value="celery")
    )
    monkeypatch.setattr(reimport, "_enqueue_committed_recovery_reimport", send)
    erased_video.raw_file.name = "sensitive_videos/recovery-source.mp4"
    erased_video.save(update_fields=["raw_file"])

    with TestCase.captureOnCommitCallbacks(execute=False) as committed:
        history_id = queue_recovery_video_reprocessing(
            erased_video, hub_reimport_notice=True
        )
        with pytest.raises(MediaOperationDeferred):
            queue_recovery_video_reprocessing(erased_video, hub_reimport_notice=True)
        assert not send.called
    assert len(committed) == 1
    committed[0]()
    send.assert_called_once()
    history = VideoProcessingHistory.objects.get(pk=history_id)
    assert history.config["recovery"] == {
        "previous_sensitive_meta_id": erased_video.sensitive_meta_id,
        "hub_reimport_notice": True,
    }


@pytest.mark.parametrize("notice", [False, True])
def test_hub_reimport_notice_requires_success_and_dismisses_per_actor(
    erased_video: VideoFile, notice: bool
) -> None:
    maintainer = User.objects.create_user(username="recovery-operator")
    other = User.objects.create_user(username="another-recovery-operator")
    history = VideoProcessingHistory.objects.create(
        video=erased_video,
        operation=VideoProcessingHistory.OPERATION_REPROCESSING,
        config={
            "kind": "video_reimport",
            "queue": "ffmpeg",
            "recovery": {"hub_reimport_notice": notice},
        },
    )
    assert visible_hub_reimport_notices([erased_video.pk], maintainer) == set()
    history.mark_running()
    history.mark_success()
    expected: set[int] = {erased_video.pk} if notice else set()
    assert visible_hub_reimport_notices([erased_video.pk], maintainer) == expected

    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=erased_video.pk)
        dismiss_hub_reimport_notice(video, maintainer)
        dismiss_hub_reimport_notice(video, maintainer)
    assert visible_hub_reimport_notices([erased_video.pk], maintainer) == set()
    assert visible_hub_reimport_notices([erased_video.pk], other) == expected
    assert AuditLedger.objects.filter(action=NOTICE_DISMISSED).count() == int(notice)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("deep/path/source.mp4", "source.mp4"),
        ("deep\\windows\\local.mp4", "local.mp4"),
        ("prefix/\u202eclip.mp4\n", "clip.mp4"),
        ("../..", None),
        (None, None),
    ],
)
def test_local_source_label_contains_only_display_basename(
    name: str | None, expected: str | None
) -> None:
    assert _local_basename(name) == expected


def test_original_name_requires_scoped_authorization_and_is_not_cacheable(
    erased_video: VideoFile, client: Client
) -> None:
    from django.test import override_settings

    VideoFile.objects.filter(pk=erased_video.pk).update(
        original_file_name="private/basename.mp4"
    )
    scoped_url = f"/api/media/videos/{erased_video.pk}/recovery-display-label/"
    assert client.get(scoped_url).status_code in {401, 403}
    role, _ = Group.objects.get_or_create(name="maintenance:write")
    outsider = User.objects.create_user(username="recovery-outsider")
    cast(Callable[[Group], None], getattr(getattr(outsider, "groups"), "add"))(role)
    client.force_login(outsider)
    assert client.get(scoped_url).status_code in {403, 404}

    administrator = User.objects.create_user(username="recovery-admin", is_staff=True)
    add_group = cast(
        Callable[[Group], None], getattr(getattr(administrator, "groups"), "add")
    )
    generic_role, _ = Group.objects.get_or_create(name="data:write")
    add_group(generic_role)
    client.force_login(administrator)
    with override_settings(ENDOREG_DEPLOYMENT_ROLE="site_node"):
        assert client.get(scoped_url).status_code == 403
        add_group(role)
        response = client.get(scoped_url)
    assert response.status_code == 200
    assert response.json() == {"original_filename": "basename.mp4"}
    assert response.headers["Cache-Control"] == "private, no-store"
    with override_settings(ENDOREG_DEPLOYMENT_ROLE="central_hub"):
        assert client.get(scoped_url).status_code == 404
