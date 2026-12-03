"""Move verified working artifacts into an isolated, manually purged quarantine."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryPurgeBlocker,
    MediaRecoveryQuarantineItem,
    MediaRecoveryQuarantineListResponse,
    MediaRecoveryQuarantinePurgeBlock,
    MediaRecoveryQuarantinePurgeResponse,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.media_recovery_quarantine import (
    MediaRecoveryQuarantineEntry,
)
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.schemas.processed_video_cleanup import cleanup_receipts
from endoreg_db.services.centers.access import resolve_allowed_center_ids
from endoreg_db.services.hub.cleanup import stored_media_name_referenced
from endoreg_db.services.hub.upload_job_files import (
    has_other_file_owner,
    inventory_path,
    mark_inventory_file_removed,
    upload_job_owns_active_attempt,
)
from endoreg_db.services.media.operation_gate import defer_if_video_media_busy
from endoreg_db.utils.encryption.encryption import load_master_read_keys
from endoreg_db.utils.file_operations import (
    atomic_move_path,
    ensure_directory,
    safe_unlink_file,
)
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.paths import get_runtime_paths

if TYPE_CHECKING:
    from django.contrib.auth.models import User


class QuarantineConflict(ValueError):
    """The proposed artifact no longer matches an authorized operation."""


@dataclass(frozen=True)
class _Identity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: str

    def matches(
        self, receipt: MediaRecoveryQuarantineEntry, *, after_rename: bool = False
    ) -> bool:
        return (
            self.device == receipt.file_device
            and self.inode == receipt.file_inode
            and self.size == receipt.size_bytes
            and self.mtime_ns == receipt.file_mtime_ns
            and (after_rename or self.ctime_ns == receipt.file_ctime_ns)
            and self.sha256 == receipt.sha256
        )


def _stat_regular(path: Path) -> os.stat_result:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise QuarantineConflict("Quarantine requires an exclusively linked file")
    return metadata


def _stat_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _authenticated_identity(path: Path) -> _Identity:
    before = _stat_identity(_stat_regular(path))
    [(status, size, digest)] = native.probe_media_recovery_files(
        [os.fsencode(path)], list(load_master_read_keys()), require_encrypted=True
    )
    if status != "authenticated" or digest is None:
        raise QuarantineConflict("Quarantine file authentication failed")
    if before != _stat_identity(_stat_regular(path)) or size != before[2]:
        raise QuarantineConflict("Quarantine file identity changed")
    return _Identity(*before, digest)


def _quarantine_root(*, create: bool) -> Path:
    storage = get_runtime_paths().storage
    root = storage / "media-recovery-quarantine"
    try:
        if storage.resolve(strict=True) != storage or root.resolve() != root:
            raise OSError("Recovery quarantine storage is aliased")
        if create and not root.exists():
            ensure_directory(root, dir_mode=0o700)
        metadata = root.lstat()
    except FileNotFoundError as exc:
        raise OSError("Recovery quarantine storage is unavailable") from exc
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise OSError("Recovery quarantine storage is not private")
    return root


def _destination(root: Path, entry_id: UUID) -> Path:
    return root / f"{entry_id.hex}.lxenc"


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _locked_source_path(video: VideoFile, inventory_entry: UploadJobFile) -> Path:
    """Call under the VideoFile, UploadJob and inventory row locks."""
    defer_if_video_media_busy(video_id=int(video.pk))
    job = inventory_entry.upload_job
    source_center = job.source_center
    if (
        not video.center_id
        or source_center is None
        or source_center.pk != video.center_id
        or not video.raw_video_hash
        or job.content_hash != video.raw_video_hash
        or inventory_entry.is_directory
        or inventory_entry.role != UploadJobFile.Role.WORKING.value
        or inventory_entry.removed_at is not None
        or upload_job_owns_active_attempt(job)
        or job.cleanup_status == UploadJob.CleanupStatus.DELETING
    ):
        raise QuarantineConflict("Recovery inventory is no longer available")
    paths = get_runtime_paths()
    path = inventory_path(inventory_entry.path)
    if path.resolve() != path or not path.is_relative_to(paths.storage):
        raise QuarantineConflict("Recovery inventory path is not confined")
    relative = path.relative_to(paths.storage).as_posix()
    names = {str(path), relative}
    if (
        has_other_file_owner(job, path)
        or stored_media_name_referenced(relative)
        or stored_media_name_referenced(str(path))
        or VideoFile.objects.filter(
            Q(raw_streamable_relative_path__in=names)
            | Q(processed_streamable_relative_path__in=names)
        ).exists()
        or VideoHlsArtifact.objects.filter(playlist_relative_path__in=names).exists()
        or any(
            relative in {receipt.source_name, receipt.replacement_name}
            for receipt in cleanup_receipts(video.meta)
        )
    ):
        raise QuarantineConflict("Recovery inventory has a media owner")
    return path


def _authenticate_transient(
    video: VideoFile, inventory_entry: UploadJobFile, path: Path, current_sha256: str
) -> _Identity:
    identity = _authenticated_identity(path)
    paths = get_runtime_paths()
    disposition = native.classify_inventory_reference(
        os.fsencode(path),
        os.fsencode(paths.runtime_root),
        [],
        [os.fsencode(root) for root in (paths.anonym_video, paths.sensitive_video)],
        inventory_entry.role,
        "regular",
        "unverified"
        if identity.sha256 in {video.raw_video_hash, current_sha256}
        else "authenticated_unreferenced_distinct",
        (True, False, True, False),
    )
    if disposition != "orphan_transient":
        raise QuarantineConflict("Recovery inventory is not an authenticated transient")
    return identity


def _require_center(actor: User | None, center_id: int | None) -> None:
    allowed = resolve_allowed_center_ids(actor)
    if (
        actor is None
        or center_id is None
        or (allowed is not None and center_id not in allowed)
    ):
        raise QuarantineConflict("Recovery quarantine is outside the operator scope")


def reserve_quarantine_recovery_artifact(
    *,
    video: VideoFile,
    inventory_entry: UploadJobFile,
    actor: User,
    reservation_id: UUID,
    expected_sha256: str,
    expected_current_sha256: str,
) -> UUID:
    """Commit this receipt with the admitted recovery item before moving bytes."""
    _require_center(actor, video.center_id)
    path = _locked_source_path(video, inventory_entry)
    identity = _authenticate_transient(
        video, inventory_entry, path, expected_current_sha256
    )
    if identity.sha256 != expected_sha256:
        raise QuarantineConflict("Recovery inventory no longer matches the plan")
    receipt, created = MediaRecoveryQuarantineEntry.objects.get_or_create(
        pk=reservation_id,
        defaults={
            "video_id": int(video.pk),
            "center_id": video.center_id,
            "inventory_entry": inventory_entry,
            "actor": actor,
            "sha256": identity.sha256,
            "current_processed_sha256": expected_current_sha256,
            "size_bytes": identity.size,
            "file_device": identity.device,
            "file_inode": identity.inode,
            "file_mtime_ns": identity.mtime_ns,
            "file_ctime_ns": identity.ctime_ns,
        },
    )
    if not created and (
        receipt.video_id != video.pk
        or receipt.center_id != video.center_id
        or receipt.inventory_entry_id != inventory_entry.pk
        or receipt.current_processed_sha256 != expected_current_sha256
        or not identity.matches(receipt)
    ):
        raise QuarantineConflict("Recovery reservation no longer matches the plan")
    return receipt.pk


@transaction.atomic
def apply_quarantine_recovery_reservation(entry_id: UUID) -> UUID:
    """Finalize a committed reservation or reconcile its interrupted rename."""
    reserved = MediaRecoveryQuarantineEntry.objects.get(pk=entry_id)
    if reserved.quarantined_at is not None:
        return reserved.pk
    video = VideoFile.objects.select_for_update().get(pk=reserved.video_id)
    if reserved.inventory_entry_id is None or reserved.center_id != video.center_id:
        raise QuarantineConflict("Recovery inventory is no longer associated")
    job_id = UploadJobFile.objects.values_list("upload_job_id", flat=True).get(
        pk=reserved.inventory_entry_id
    )
    job = UploadJob.objects.select_for_update().get(pk=job_id)
    inventory_entry = UploadJobFile.objects.select_for_update().get(
        pk=reserved.inventory_entry_id, upload_job=job
    )
    inventory_entry.upload_job = job
    receipt = MediaRecoveryQuarantineEntry.objects.select_for_update().get(pk=entry_id)
    if receipt.quarantined_at is not None:
        return receipt.pk
    _require_center(receipt.actor, video.center_id)
    path = _locked_source_path(video, inventory_entry)
    root = _quarantine_root(create=True)
    destination = _destination(root, receipt.pk)
    if _exists(path):
        if not video.processed_file:
            raise QuarantineConflict("Current processed generation is missing")
        try:
            current_sha256 = get_file_hash(video.processed_file)
        except (OSError, ValueError) as exc:
            raise QuarantineConflict(
                "Current processed generation is unverifiable"
            ) from exc
        if current_sha256 != receipt.current_processed_sha256:
            raise QuarantineConflict("Current processed generation changed")
        identity = _authenticate_transient(video, inventory_entry, path, current_sha256)
        if (
            not identity.matches(receipt)
            or _exists(destination)
            or identity.device != root.stat().st_dev
        ):
            raise QuarantineConflict("Recovery reservation no longer matches its file")
        atomic_move_path(source=path, destination=destination)
    identity = _authenticated_identity(destination)
    if not identity.matches(receipt, after_rename=True):
        raise QuarantineConflict("Recovery quarantine identity changed")
    mark_inventory_file_removed(path)
    receipt.file_ctime_ns = identity.ctime_ns
    receipt.quarantined_at = timezone.now()
    receipt.save(update_fields=["file_ctime_ns", "quarantined_at"])
    return receipt.pk


def _scoped(actor: User) -> QuerySet[MediaRecoveryQuarantineEntry]:
    entries = MediaRecoveryQuarantineEntry.objects.filter(quarantined_at__isnull=False)
    allowed = resolve_allowed_center_ids(actor)
    return entries if allowed is None else entries.filter(center_id__in=allowed)


def list_recovery_quarantine(
    actor: User, *, limit: int, offset: int
) -> MediaRecoveryQuarantineListResponse:
    entries = (
        _scoped(actor).filter(purged_at__isnull=True).order_by("-quarantined_at", "pk")
    )
    return MediaRecoveryQuarantineListResponse(
        total_count=entries.count(),
        items=tuple(
            MediaRecoveryQuarantineItem(
                id=entry.pk,
                video_id=entry.video_id,
                finding="inventory_orphan_transient",
                size_bytes=entry.size_bytes,
                quarantined_at=entry.quarantined_at,
                actor_id=entry.actor_id,
            )
            for entry in entries[offset : offset + limit]
            if entry.quarantined_at is not None
        ),
    )


def _lock_receipt(entry_id: UUID, actor: User) -> MediaRecoveryQuarantineEntry:
    return _scoped(actor).select_for_update().get(pk=entry_id)


def _require_matching_receipt(
    path: Path, receipt: MediaRecoveryQuarantineEntry
) -> None:
    if not _authenticated_identity(path).matches(receipt):
        raise QuarantineConflict("Recovery quarantine identity changed")


def _purge_one(entry_id: UUID, actor: User) -> None:
    # Persist the manual authorization before unlink so an interrupted request
    # can reconcile an absent artifact on another explicit request.
    with transaction.atomic(durable=True):
        receipt = _lock_receipt(entry_id, actor)
        if receipt.purged_at is not None:
            return
        if receipt.purge_authorized_at is None:
            _require_matching_receipt(
                _destination(_quarantine_root(create=False), receipt.pk), receipt
            )
            receipt.purge_authorized_at = timezone.now()
            receipt.save(update_fields=["purge_authorized_at"])
            AuditLedger.objects.create(
                user=actor,
                object_type="media_recovery_quarantine_entry",
                object_pk=str(receipt.pk),
                action="recovery_quarantine_purge_authorized",
                data={"video_id": receipt.video_id},
            )
    with transaction.atomic():
        receipt = _lock_receipt(entry_id, actor)
        if receipt.purged_at is not None:
            return
        path = _destination(_quarantine_root(create=False), receipt.pk)
        if _exists(path):
            _require_matching_receipt(path, receipt)
            safe_unlink_file(path, missing_ok=False)
        receipt.purged_at = timezone.now()
        receipt.save(update_fields=["purged_at"])
        AuditLedger.objects.create(
            user=actor,
            object_type="media_recovery_quarantine_entry",
            object_pk=str(receipt.pk),
            action="recovery_quarantine_purged",
            data={"video_id": receipt.video_id, "size_bytes": receipt.size_bytes},
        )


def purge_recovery_quarantine(
    entry_ids: tuple[UUID, ...], *, actor: User
) -> MediaRecoveryQuarantinePurgeResponse:
    purged: list[UUID] = []
    blocked: list[MediaRecoveryQuarantinePurgeBlock] = []
    for entry_id in entry_ids:
        code: MediaRecoveryPurgeBlocker
        try:
            _purge_one(entry_id, actor)
        except MediaRecoveryQuarantineEntry.DoesNotExist:
            code = "not_found"
        except (QuarantineConflict, FileNotFoundError):
            code = "file_changed"
        except (OSError, RuntimeError):
            code = "storage_unavailable"
        else:
            purged.append(entry_id)
            continue
        blocked.append(MediaRecoveryQuarantinePurgeBlock(item_id=entry_id, code=code))
    return MediaRecoveryQuarantinePurgeResponse(
        purged_ids=tuple(purged), blocked=tuple(blocked)
    )
