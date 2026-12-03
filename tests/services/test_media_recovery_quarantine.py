from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import Group, User
from django.core.files.base import ContentFile
from django.db import transaction
from django.test import Client
from django.utils import timezone

from endoreg_db.authz import permissions
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models import Center, UploadJob, VideoFile
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.media_recovery_quarantine import (
    MediaRecoveryQuarantineEntry,
)
from endoreg_db.models.media.operation_lease import MediaOperationLease
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.services.media.recovery import quarantine
from endoreg_db.utils.encryption.encrypted import EncryptedStorage
from endoreg_db.utils.file_operations import atomic_write_file
from endoreg_db.utils.paths import get_runtime_paths

pytestmark = pytest.mark.django_db(transaction=True)
PAYLOAD = b"synthetic recovered artifact"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
CURRENT = b"synthetic current processed artifact"
CURRENT_DIGEST = hashlib.sha256(CURRENT).hexdigest()


@pytest.fixture
def maintainer() -> User:
    user = User.objects.create_user(username="recovery-operator", is_staff=True)
    user.groups.add(Group.objects.get_or_create(name="maintenance:write")[0])  # pyright: ignore[reportUnknownMemberType]
    return user


@pytest.fixture
def candidate() -> tuple[VideoFile, UploadJobFile, Path]:
    center = Center.objects.create(name=f"recovery-{uuid4().hex}")
    raw_hash = hashlib.sha256(b"synthetic raw").hexdigest()
    video = VideoFile.objects.create(center=center, raw_video_hash=raw_hash)
    video.processed_file.save(f"{raw_hash}.mp4", ContentFile(CURRENT))
    job = UploadJob.objects.create(
        source_center=center,
        content_hash=raw_hash,
        content_type="video/mp4",
        status=UploadJob.Status.ERROR,
        error_code=UploadJob.ErrorCode.PROCESSING_FAILED,
        retryable=False,
    )
    storage = EncryptedStorage(location=get_runtime_paths().anonym_video)
    name = storage.save(f".{uuid4().hex}.mp4.abcd_123.tmp", ContentFile(PAYLOAD))
    path = Path(storage.path(name))
    entry = UploadJobFile.objects.create(
        upload_job=job, path=str(path), role=UploadJobFile.Role.WORKING
    )
    return video, entry, path


def _reserve(candidate: tuple[VideoFile, UploadJobFile, Path], actor: User) -> UUID:
    video, entry, _ = candidate
    with transaction.atomic():
        return quarantine.reserve_quarantine_recovery_artifact(
            video=video,
            inventory_entry=entry,
            actor=actor,
            reservation_id=uuid4(),
            expected_sha256=DIGEST,
            expected_current_sha256=CURRENT_DIGEST,
        )


def _moved_path(receipt_id: UUID) -> Path:
    return (
        get_runtime_paths().storage
        / "media-recovery-quarantine"
        / f"{receipt_id.hex}.lxenc"
    )


def test_quarantine_move_and_purge_are_repeatable(
    candidate: tuple[VideoFile, UploadJobFile, Path], maintainer: User
) -> None:
    video, inventory, source = candidate
    receipt = _reserve(candidate, maintainer)
    assert (
        quarantine.list_recovery_quarantine(maintainer, limit=20, offset=0).items == ()
    )
    assert quarantine.apply_quarantine_recovery_reservation(receipt) == receipt
    assert quarantine.apply_quarantine_recovery_reservation(receipt) == receipt
    inventory.refresh_from_db()
    assert inventory.removed_at is not None
    assert not source.exists()
    assert _moved_path(receipt).exists()
    neighbor = User.objects.create_user(username="non-maintainer")
    assert not quarantine.list_recovery_quarantine(neighbor, limit=20, offset=0).items
    denied = quarantine.purge_recovery_quarantine((receipt,), actor=neighbor)
    assert denied.blocked[0].code == "not_found"
    listed = quarantine.list_recovery_quarantine(maintainer, limit=20, offset=0)
    assert listed.items[0].video_id == video.pk
    assert _moved_path(receipt).exists()
    for _ in range(2):
        purged = quarantine.purge_recovery_quarantine((receipt,), actor=maintainer)
        assert purged.purged_ids == (receipt,)
    assert not _moved_path(receipt).exists()
    assert (
        AuditLedger.objects.filter(
            object_pk=str(receipt), action="recovery_quarantine_purged"
        ).count()
        == 1
    )


def test_rename_recovery_uses_the_durable_identity(
    candidate: tuple[VideoFile, UploadJobFile, Path],
    maintainer: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, source = candidate
    receipt = _reserve(candidate, maintainer)
    move = quarantine.atomic_move_path

    def interrupt_after_move(*, source: Path, destination: Path) -> Path:
        move(source=source, destination=destination)
        raise OSError("simulated worker interrupt after rename")

    with monkeypatch.context() as scoped:
        scoped.setattr(quarantine, "atomic_move_path", interrupt_after_move)
        with pytest.raises(OSError, match="simulated worker"):
            quarantine.apply_quarantine_recovery_reservation(receipt)
    pending = MediaRecoveryQuarantineEntry.objects.get(pk=receipt)
    assert pending.quarantined_at is None
    assert not source.exists()
    assert quarantine.apply_quarantine_recovery_reservation(receipt) == receipt
    pending.refresh_from_db()
    assert pending.quarantined_at is not None


def test_manual_purge_refuses_changed_file(
    candidate: tuple[VideoFile, UploadJobFile, Path], maintainer: User
) -> None:
    receipt = _reserve(candidate, maintainer)
    quarantine.apply_quarantine_recovery_reservation(receipt)
    moved = _moved_path(receipt)
    atomic_write_file(destination=moved, content=[b"changed synthetic file"])
    purged = quarantine.purge_recovery_quarantine((receipt,), actor=maintainer)
    assert purged.purged_ids == ()
    assert purged.blocked[0].code == "file_changed"
    assert moved.read_bytes() == b"changed synthetic file"
    assert (
        MediaRecoveryQuarantineEntry.objects.get(pk=receipt).purge_authorized_at is None
    )


def test_finish_defers_busy_record_and_blocks_processed_generation_drift(
    candidate: tuple[VideoFile, UploadJobFile, Path], maintainer: User
) -> None:
    video, _, source = candidate
    receipt = _reserve(candidate, maintainer)
    lease = MediaOperationLease.objects.create(
        video=video,
        lease_type=MediaOperationLease.LEASE_STREAM,
        token=uuid4(),
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    with pytest.raises(MediaOperationDeferred):
        quarantine.apply_quarantine_recovery_reservation(receipt)
    assert source.exists()
    lease.delete()
    video.processed_file.save(f"{uuid4().hex}.mp4", ContentFile(b"new generation"))
    with pytest.raises(quarantine.QuarantineConflict, match="generation changed"):
        quarantine.apply_quarantine_recovery_reservation(receipt)
    assert source.exists()
    assert not _moved_path(receipt).exists()


def test_rerun_manual_purge_recovers_interrupted_removal(
    candidate: tuple[VideoFile, UploadJobFile, Path],
    maintainer: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt = _reserve(candidate, maintainer)
    quarantine.apply_quarantine_recovery_reservation(receipt)
    unlink = quarantine.safe_unlink_file

    def interrupt_after_unlink(path: Path, *, missing_ok: bool) -> None:
        unlink(path, missing_ok=missing_ok)
        raise OSError("simulated worker interrupt after unlink")

    with monkeypatch.context() as scoped:
        scoped.setattr(quarantine, "safe_unlink_file", interrupt_after_unlink)
        result = quarantine.purge_recovery_quarantine((receipt,), actor=maintainer)
        assert result.blocked[0].code == "storage_unavailable"
    assert not _moved_path(receipt).exists()
    pending = MediaRecoveryQuarantineEntry.objects.get(pk=receipt)
    assert pending.purge_authorized_at is not None
    assert pending.purged_at is None
    assert quarantine.purge_recovery_quarantine(
        (receipt,), actor=maintainer
    ).purged_ids == (receipt,)


def test_plan_digest_mismatch_keeps_source(
    candidate: tuple[VideoFile, UploadJobFile, Path], maintainer: User
) -> None:
    video, entry, source = candidate
    receipt = uuid4()
    with transaction.atomic(), pytest.raises(quarantine.QuarantineConflict):
        quarantine.reserve_quarantine_recovery_artifact(
            video=video,
            inventory_entry=entry,
            actor=maintainer,
            reservation_id=receipt,
            expected_sha256="a" * 64,
            expected_current_sha256=CURRENT_DIGEST,
        )
    assert source.exists()
    assert not MediaRecoveryQuarantineEntry.objects.filter(pk=receipt).exists()


def test_quarantine_api_uses_only_entry_ids(
    candidate: tuple[VideoFile, UploadJobFile, Path],
    maintainer: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(permissions, "is_debug_mode", lambda: False)
    receipt = _reserve(candidate, maintainer)
    quarantine.apply_quarantine_recovery_reservation(receipt)
    client = Client()
    url = "/api/media/storage/quarantine/"
    assert client.get(url).status_code in {401, 403}
    reader = User.objects.create_user(username="recovery-reader", is_staff=True)
    reader.groups.add(Group.objects.get_or_create(name="maintenance:read")[0])  # pyright: ignore[reportUnknownMemberType]
    client.force_login(reader)
    assert client.get(url).status_code == 200
    denied = client.post(
        f"{url}purge/", {"entry_ids": [str(receipt)]}, content_type="application/json"
    )
    assert denied.status_code == 403
    assert _moved_path(receipt).exists()
    client.force_login(maintainer)
    response = client.get(url, {"limit": 1})
    assert response.status_code == 200
    entry = response.json()["items"][0]
    assert entry["id"] == str(receipt)
    assert set(entry) == {
        "id",
        "video_id",
        "finding",
        "size_bytes",
        "quarantined_at",
        "actor_id",
    }

    response = client.post(
        f"{url}purge/",
        {"entry_ids": [str(receipt)], "path": str(_moved_path(receipt))},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert _moved_path(receipt).exists()
    response = client.post(
        f"{url}purge/", {"entry_ids": [str(receipt)]}, content_type="application/json"
    )
    assert response.status_code == 200
    assert response.json() == {"purged_ids": [str(receipt)], "blocked": []}
