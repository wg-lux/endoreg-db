"""Re-plan under backend locks and execute only an option issued by Rust."""

from __future__ import annotations

from typing import assert_never

from django.contrib.auth.models import User
from django.db import OperationalError, transaction

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.media_recovery import MediaRecoveryItem, RecoveryRunScope
from endoreg_db.models.media.media_recovery_quarantine import (
    MediaRecoveryQuarantineEntry,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.services.media.integrity import mark_video_integrity_lost
from endoreg_db.services.media.recovery.facts import collect_video_facts
from endoreg_db.services.media.recovery.states import MediaRecoveryItemEvent
from endoreg_db.services.media.recovery.quarantine import (
    QuarantineConflict,
    apply_quarantine_recovery_reservation,
    reserve_quarantine_recovery_artifact,
)
from endoreg_db.services.media.recovery.video_actions import (
    RecoveryActionBlocked,
    delete_recovery_video,
    queue_recovery_video_reprocessing,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryAction,
    MediaRecoveryFactsPayload,
    MediaRecoveryOption,
    MediaRecoveryPlan,
)


_SUPPORTED_ACTIONS: tuple[MediaRecoveryAction, ...] = (
    "none_required",
    "quarantine",
    "keep_and_retain",
    "offer_identity_preserving_revalidation",
    "delete_record",
    "queue_reprocessing_from_raw",
    "mark_lost",
)


def _facts(
    video: VideoFile, scope: RecoveryRunScope, *, lock: bool = False
) -> MediaRecoveryFactsPayload:
    return collect_video_facts(
        video,
        supported_actions=_SUPPORTED_ACTIONS,
        lock=lock,
        checks=tuple(scope.checks or ()),
    )


def plan_video(video: VideoFile, *, scope: RecoveryRunScope) -> MediaRecoveryPlan:
    return MediaRecoveryPlan.model_validate_json(
        native.plan_media_recovery(_facts(video, scope).model_dump_json())
    )


def _execute_action(
    option: MediaRecoveryOption,
    video: VideoFile,
    *,
    inventory_id: int | None,
) -> None:
    match option.action:
        case "none_required" | "offer_identity_preserving_revalidation":
            # The reviewer must explicitly complete approval on the separate
            # identity-preserving endpoint. Selecting an offer cannot approve.
            return
        case "keep_and_retain":
            if inventory_id is None:
                raise RecoveryActionBlocked("inventory_missing")
            updated = UploadJobFile.objects.filter(
                pk=inventory_id, role=UploadJobFile.Role.WORKING
            ).update(role=UploadJobFile.Role.RETAINED)
            if updated != 1:
                raise RecoveryActionBlocked("inventory_changed")
        case "delete_record":
            delete_recovery_video(video)
        case "queue_reprocessing_from_raw":
            queue_recovery_video_reprocessing(
                video,
                hub_reimport_notice="hub_reimport_notice" in option.consequences,
            )
        case "mark_lost":
            mark_video_integrity_lost(
                video, "operator_confirmed_media_integrity_failure"
            )
        case (
            "blocked"
            | "quarantine"
            | "route_to_generation_cleanup"
            | "repair_integrity"
        ):
            raise RecoveryActionBlocked("action_unavailable")
        case _ as impossible:
            assert_never(impossible)  # pyright: ignore[reportUnreachable]


def _record_result(item: MediaRecoveryItem, event: MediaRecoveryItemEvent) -> None:
    item.status = native.transition_media_recovery_item(item.status, event)
    item.save(update_fields=["status"])


def execute_item(
    item: MediaRecoveryItem,
    *,
    actor: User,
    video: VideoFile | None,
    decision: MediaRecoveryAction,
    scope: RecoveryRunScope,
) -> None:
    _record_result(item, MediaRecoveryItemEvent.START_APPLY)
    if video is None:
        _record_result(item, MediaRecoveryItemEvent.DRIFTED)
        return
    facts = _facts(video, scope, lock=True)
    facts_json = facts.model_dump_json()
    admission = native.media_recovery_apply_admission(item.plan_digest, facts_json)
    match admission:
        case "deferred":
            _record_result(item, MediaRecoveryItemEvent.DEFERRED)
            return
        case "drifted":
            _record_result(item, MediaRecoveryItemEvent.DRIFTED)
            return
        case "ready":
            pass
        case _:
            raise RuntimeError("Unknown native recovery admission")

    stored_finding = item.read_plan()
    current_plan = MediaRecoveryPlan.model_validate_json(
        native.plan_media_recovery(facts_json)
    )
    if stored_finding not in current_plan.findings:
        _record_result(item, MediaRecoveryItemEvent.DRIFTED)
        return
    option = next(
        (option for option in stored_finding.options if option.action == decision), None
    )
    if option is None:
        _record_result(item, MediaRecoveryItemEvent.BLOCKED)
        return

    try:
        with transaction.atomic():
            if decision == "quarantine":
                _reserve_quarantine(
                    item,
                    video,
                    facts,
                    actor=actor,
                    inventory_id=stored_finding.evidence.inventory_id,
                )
                return
            _execute_action(
                option, video, inventory_id=stored_finding.evidence.inventory_id
            )
            _audit_result(item, actor, decision)
    except MediaOperationDeferred:
        _record_result(item, MediaRecoveryItemEvent.DEFERRED)
        return
    except (QuarantineConflict, RecoveryActionBlocked):
        _record_result(item, MediaRecoveryItemEvent.BLOCKED)
        return
    _record_result(item, MediaRecoveryItemEvent.APPLIED)


def _reserve_quarantine(
    item: MediaRecoveryItem,
    video: VideoFile,
    facts: MediaRecoveryFactsPayload,
    *,
    actor: User,
    inventory_id: int | None,
) -> None:
    digest = next(
        (fact.sha256 for fact in facts.inventory if fact.inventory_id == inventory_id),
        None,
    )
    if inventory_id is None or digest is None or facts.processed.sha256 is None:
        raise RecoveryActionBlocked("inventory_missing")
    entry = UploadJobFile.objects.get(pk=inventory_id)
    reserve_quarantine_recovery_artifact(
        video=video,
        inventory_entry=entry,
        actor=actor,
        reservation_id=item.pk,
        expected_sha256=digest,
        expected_current_sha256=facts.processed.sha256,
    )


def finish_quarantine_item(item: MediaRecoveryItem, *, actor: User) -> bool:
    """Finish a durable reservation, including one interrupted after rename."""
    try:
        with transaction.atomic():
            apply_quarantine_recovery_reservation(item.pk)
            _audit_result(item, actor, "quarantine")
    except MediaOperationDeferred:
        _record_result(item, MediaRecoveryItemEvent.DEFERRED)
        return True
    except (QuarantineConflict, MediaRecoveryQuarantineEntry.DoesNotExist):
        _record_result(item, MediaRecoveryItemEvent.BLOCKED)
        return True
    except (OSError, OperationalError):
        return False
    _record_result(item, MediaRecoveryItemEvent.APPLIED)
    return True


def _audit_result(
    item: MediaRecoveryItem, actor: User, decision: MediaRecoveryAction
) -> None:
    # IDs, typed decisions and the plan digest are the only receipt data.
    AuditLedger.objects.create(
        user=actor,
        object_type="MediaRecoveryItem",
        object_pk=str(item.pk),
        action="media_recovery_applied",
        data={
            "run_id": str(item.run_id),
            "item_id": str(item.pk),
            "plan_digest": item.run.plan_digest,
            "action": decision,
        },
    )
