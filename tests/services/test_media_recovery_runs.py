# pyright: reportPrivateUsage=false
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import Protocol, cast
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import Group, User
from django.db import connection, transaction
from django.utils import timezone
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryApplyRequest,
    MediaRecoveryDecision,
    MediaRecoveryDecisionsRequest,
    MediaRecoveryStartRequest,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryItem as MediaRecoveryItemPayload,
)
from rest_framework.test import APIClient

from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.media_recovery import MediaRecoveryItem, MediaRecoveryRun
from endoreg_db.models.media.operation_lease import MediaOperationLease
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.services.hub.upload_job_files import register_upload_job_file
from endoreg_db.services.media.recovery import runs
from endoreg_db.utils.file_operations import atomic_write_file
from endoreg_db.utils.paths import get_runtime_paths

pytestmark = pytest.mark.django_db


class _Groups(Protocol):
    def add(self, group: Group) -> None: ...


class _ActorGroups(Protocol):
    groups: _Groups


def _assign_maintenance_role(actor: User) -> None:
    cast(_ActorGroups, actor).groups.add(
        Group.objects.get_or_create(name="maintenance:write")[0]
    )


@pytest.fixture
def maintainer() -> User:
    actor = User.objects.create_user(username="recovery-maintainer", is_staff=True)
    _assign_maintenance_role(actor)
    return actor


@pytest.fixture
def missing_processed_video() -> VideoFile:
    return VideoFile.objects.create(
        center=Center.objects.create(name="Recovery fixture"),
        raw_video_hash="a" * 64,
        processed_video_hash="b" * 64,
    )


@pytest.fixture
def manual_worker_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    def dispatch(_run_id: UUID) -> None:
        pass

    monkeypatch.setattr(runs, "_dispatch", dispatch)


def _plan(maintainer: User, video: VideoFile) -> MediaRecoveryRun:
    run = runs.start_run(
        MediaRecoveryStartRequest(video_ids=(video.pk,)),
        maintainer,
    )
    assert runs.run_worker(run.pk, uuid4()) == "awaiting_decision"
    run.refresh_from_db()
    return run


def _choose(maintainer: User, run: MediaRecoveryRun) -> MediaRecoveryRun:
    item = run.items.get(finding="processed_output_missing_no_raw")
    return runs.choose_actions(
        run.pk,
        MediaRecoveryDecisionsRequest(
            state_version=run.state_version,
            decisions=(MediaRecoveryDecision(item_id=item.pk, action="mark_lost"),),
        ),
        maintainer,
    )


def _apply_request(run: MediaRecoveryRun) -> MediaRecoveryApplyRequest:
    return MediaRecoveryApplyRequest(
        state_version=run.state_version,
        plan_digest=run.plan_digest,
    )


def test_review_apply_is_versioned_and_exact_replay_is_idempotent(
    maintainer: User, missing_processed_video: VideoFile
) -> None:
    planned = _plan(maintainer, missing_processed_video)
    before_decisions = _apply_request(planned)
    selected = _choose(maintainer, planned)
    assert selected.state_version == planned.state_version + 1
    with pytest.raises(runs.MediaRecoveryConflict, match="state_conflict"):
        _choose(maintainer, planned)
    with pytest.raises(runs.MediaRecoveryConflict, match="state_conflict"):
        runs.queue_apply(planned.pk, before_decisions, maintainer)
    with pytest.raises(runs.MediaRecoveryConflict, match="digest_mismatch"):
        runs.queue_apply(
            planned.pk,
            MediaRecoveryApplyRequest(
                state_version=selected.state_version, plan_digest="f" * 64
            ),
            maintainer,
        )
    payload = _apply_request(selected)
    assert runs.queue_apply(planned.pk, payload, maintainer).status == "apply_queued"
    assert runs.run_worker(planned.pk, uuid4()) == "completed"
    assert runs.queue_apply(planned.pk, payload, maintainer).status == "completed"
    assert runs.run_worker(planned.pk, uuid4()) == "completed"
    item = planned.items.get()
    assert item.status == "applied"
    receipt = AuditLedger.objects.get(
        object_pk=str(item.pk), action="media_recovery_applied"
    )
    assert set(receipt.data) == {"run_id", "item_id", "plan_digest", "action"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("manual_worker_dispatch")
def test_concurrent_apply_deliveries_write_one_receipt(
    maintainer: User,
    missing_processed_video: VideoFile,
) -> None:
    selected = _choose(maintainer, _plan(maintainer, missing_processed_video))
    run_id = selected.pk
    runs.queue_apply(run_id, _apply_request(selected), maintainer)
    ready = Barrier(2, timeout=10)

    def apply() -> str:
        try:
            ready.wait()
            return runs.run_worker(run_id, uuid4())
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        deliveries = (pool.submit(apply), pool.submit(apply))
        statuses = {delivery.result(timeout=20) for delivery in deliveries}

    assert statuses in ({"completed"}, {"applying", "completed"})
    selected.refresh_from_db()
    assert selected.status == "completed"
    item = selected.items.get()
    assert item.status == "applied"
    assert (
        AuditLedger.objects.filter(
            object_pk=str(item.pk), action="media_recovery_applied"
        ).count()
        == 1
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("manual_worker_dispatch")
def test_run_detail_holds_the_run_lock_while_reading_items(
    maintainer: User,
    missing_processed_video: VideoFile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _plan(maintainer, missing_processed_video)
    run_id = run.pk
    project_item = runs._item_payload

    def concurrent_lock_available() -> bool:
        try:
            with transaction.atomic():
                return (
                    MediaRecoveryRun.objects.select_for_update(skip_locked=True)
                    .filter(pk=run_id)
                    .exists()
                )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def verify_lock(item: MediaRecoveryItem) -> MediaRecoveryItemPayload:
            assert not pool.submit(concurrent_lock_available).result(timeout=10)
            return project_item(item)

        monkeypatch.setattr(runs, "_item_payload", verify_lock)
        detail = runs.run_detail(run_id, maintainer)

    assert detail.state_version == run.state_version
    assert len(detail.items) == 1


@pytest.mark.parametrize(
    ("change", "expected"), [("artifact", "drifted"), ("lease", "deferred")]
)
def test_apply_replans_under_lock_before_any_action(
    maintainer: User, missing_processed_video: VideoFile, change: str, expected: str
) -> None:
    planned = _plan(maintainer, missing_processed_video)
    selected = _choose(maintainer, planned)
    payload = _apply_request(selected)
    runs.queue_apply(planned.pk, payload, maintainer)
    if change == "artifact":
        VideoFile.objects.filter(pk=missing_processed_video.pk).update(
            processed_video_hash="c" * 64
        )
    else:
        MediaOperationLease.objects.create(
            video=missing_processed_video,
            lease_type=MediaOperationLease.LEASE_STREAM,
            expires_at=timezone.now() + timedelta(minutes=5),
            metadata={"file_type": "raw"},
        )
    assert runs.run_worker(planned.pk, uuid4()) == "completed_with_blocks"
    item = planned.items.get()
    assert item.status == expected
    assert not AuditLedger.objects.filter(object_pk=str(item.pk)).exists()
    missing_processed_video.refresh_from_db()
    assert (missing_processed_video.meta or {}).get("integrity_status") != "lost"


def test_recovery_api_rejects_other_maintainer_access(
    maintainer: User, missing_processed_video: VideoFile
) -> None:
    client = APIClient()
    client.force_authenticate(maintainer)
    started = client.post(
        "/api/media/recovery/runs/",
        {"video_ids": [missing_processed_video.pk]},
        format="json",
    )
    assert started.status_code == 202
    run_id = started.json()["id"]
    outsider = User.objects.create_user(username="other-maintainer", is_staff=True)
    _assign_maintenance_role(outsider)
    client.force_authenticate(outsider)
    response = client.get(f"/api/media/recovery/runs/{run_id}/")
    assert response.status_code == 404
    assert response.json() == {"code": "not_found"}


def test_recovery_api_rejects_untyped_review_text(
    maintainer: User, missing_processed_video: VideoFile
) -> None:
    planned = _plan(maintainer, missing_processed_video)
    item = planned.items.get()
    client = APIClient()
    client.force_authenticate(maintainer)
    response = client.post(
        f"/api/media/recovery/runs/{planned.pk}/decisions/",
        {
            "state_version": planned.state_version,
            "decisions": [
                {
                    "item_id": str(item.pk),
                    "action": "mark_lost",
                    "comment": "untyped text",
                }
            ],
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {"code": "invalid_request"}
    item.refresh_from_db()
    assert item.decision == ""


def test_stale_planning_claim_is_revoked(
    maintainer: User, missing_processed_video: VideoFile
) -> None:
    run = runs.start_run(
        MediaRecoveryStartRequest(video_ids=(missing_processed_video.pk,)), maintainer
    )
    abandoned_claim = uuid4()
    assert runs._claim(run.pk, abandoned_claim) is not None
    MediaRecoveryRun.objects.filter(pk=run.pk).update(
        updated_at=timezone.now() - timedelta(hours=3)
    )
    assert runs.recover_stale_runs() == 1
    run.refresh_from_db()
    assert run.status == "planning_queued"
    assert run.claim_token is None
    assert runs.run_worker(run.pk, uuid4()) == "awaiting_decision"


def test_plan_reports_guarded_deletion_blocker_without_mutating(
    maintainer: User, missing_processed_video: VideoFile
) -> None:
    job = UploadJob.objects.create(
        source_center_id=missing_processed_video.center_id,
        content_hash=missing_processed_video.raw_video_hash,
        content_type="video/mp4",
        status=UploadJob.Status.ERROR,
        error_code=UploadJob.ErrorCode.PROCESSING_FAILED,
    )
    artifact = get_runtime_paths().managed_anonymized_videos / "unproven-generation.mp4"
    atomic_write_file(destination=artifact, content=[b"synthetic unknown artifact"])
    register_upload_job_file(job.pk, artifact, role=UploadJobFile.Role.WORKING)
    planned = _plan(maintainer, missing_processed_video)
    blocker = planned.items.get(finding="deletion_blocked").read_plan()
    assert blocker.evidence.blocker == "source_path_unsafe"
    assert tuple(option.action for option in blocker.options) == ("blocked",)
    assert artifact.read_bytes() == b"synthetic unknown artifact"
