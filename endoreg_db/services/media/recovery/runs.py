"""Center-scoped planning and fenced worker state for durable recovery runs."""

from __future__ import annotations

import logging
from datetime import timedelta
from uuid import UUID

from django.contrib.auth.models import Group, User
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from kombu.exceptions import OperationalError
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryAction,
    MediaRecoveryApplyRequest,
    MediaRecoveryDecisionsRequest,
    MediaRecoveryErrorCode,
    MediaRecoveryRunDetail,
    MediaRecoveryRunSummary,
    MediaRecoveryStartRequest,
)
from lx_dtypes.models.contracts.media_recovery import (
    MediaRecoveryItem as MediaRecoveryItemPayload,
)
from pydantic import TypeAdapter

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.authz.policy import satisfies
from endoreg_db.models.media.media_recovery import (
    MediaRecoveryItem,
    MediaRecoveryRun,
    RecoveryRunScope,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.services.centers.access import resolve_allowed_center_ids
from endoreg_db.services.jobs.heavy_jobs import (
    HeavyJobKind,
    ensure_secure_transport_for_job_kind,
    queue_for_job_kind,
)
from endoreg_db.services.media.recovery.states import (
    MediaRecoveryItemEvent,
    MediaRecoveryRunEvent,
)

logger = logging.getLogger(__name__)
WORKER_LIMIT_SECONDS = 2 * 60 * 60
_STALE_GRACE = timedelta(seconds=WORKER_LIMIT_SECONDS, minutes=5)
_REDISPATCH_DELAY = timedelta(minutes=5)
_DECISION = TypeAdapter[MediaRecoveryAction](MediaRecoveryAction)


class MediaRecoveryConflict(ValueError):
    code: MediaRecoveryErrorCode

    def __init__(self, code: MediaRecoveryErrorCode):
        self.code = code
        super().__init__(code)


def _check_actor(actor: User, scope: RecoveryRunScope, *, write: bool) -> None:
    needed = "maintenance:write" if write else "maintenance:read"
    if not actor.is_active or not satisfies(
        set(Group.objects.filter(user=actor).values_list("name", flat=True)),
        needed,
        allow_generic=False,
    ):
        raise MediaRecoveryConflict("access_revoked")
    current = resolve_allowed_center_ids(actor)
    if current is None:
        return
    if scope.center_ids is None or not set(scope.center_ids).issubset(current):
        raise MediaRecoveryConflict("access_revoked")


def _videos(scope: RecoveryRunScope) -> QuerySet[VideoFile]:
    videos = VideoFile.objects.order_by("pk")
    if scope.center_ids is not None:
        videos = videos.filter(center_id__in=scope.center_ids)
    if scope.requested_video_ids:
        videos = videos.filter(pk__in=scope.requested_video_ids)
    return videos


def _lock_run(run_id: UUID, actor: User, *, write: bool) -> MediaRecoveryRun:
    try:
        run = MediaRecoveryRun.objects.select_for_update().get(
            pk=run_id, requested_by=actor
        )
    except MediaRecoveryRun.DoesNotExist as exc:
        raise MediaRecoveryConflict("not_found") from exc
    _check_actor(actor, run.read_scope(), write=write)
    return run


def _dispatch(run_id: UUID) -> None:
    from endoreg_db.tasks import run_media_recovery_task

    queue = queue_for_job_kind(HeavyJobKind.MAINTENANCE)
    try:
        ensure_secure_transport_for_job_kind(HeavyJobKind.MAINTENANCE)
        run_media_recovery_task.apply_async(
            args=(str(run_id),),
            queue=queue,
            routing_key=queue,
            soft_time_limit=WORKER_LIMIT_SECONDS - 60,
            time_limit=WORKER_LIMIT_SECONDS,
        )
    except (OperationalError, RuntimeError) as exc:
        # The persisted queued state is the dispatch outbox. A later beat tick
        # can safely retry without selecting or applying an item twice.
        logger.warning(
            "Media recovery dispatch deferred run=%s error_type=%s",
            run_id,
            type(exc).__name__,
        )


def _dispatch_after_commit(run: MediaRecoveryRun) -> None:
    run_id = run.pk
    transaction.on_commit(lambda: _dispatch(run_id))


def _next_run_status(current: str, event: MediaRecoveryRunEvent) -> str:
    try:
        return native.transition_media_recovery_run(current, event)
    except ValueError as exc:
        raise MediaRecoveryConflict("state_conflict") from exc


def _advance(
    run: MediaRecoveryRun, event: MediaRecoveryRunEvent, *, claim: UUID | None = None
) -> None:
    status = _next_run_status(run.status, event)
    updated_at = timezone.now()
    version = run.state_version + 1
    updated = MediaRecoveryRun.objects.filter(
        pk=run.pk, state_version=run.state_version, status=run.status
    ).update(
        status=status,
        state_version=version,
        claim_token=claim,
        applied_from_version=run.applied_from_version,
        updated_at=updated_at,
        plan_digest=run.plan_digest,
    )
    if updated != 1:
        raise MediaRecoveryConflict("state_conflict")
    run.status = status
    run.state_version = version
    run.claim_token = claim
    run.updated_at = updated_at


@transaction.atomic
def start_run(payload: MediaRecoveryStartRequest, actor: User) -> MediaRecoveryRun:
    allowed = resolve_allowed_center_ids(actor)
    requested = sorted(payload.video_ids or ())
    scope = RecoveryRunScope(
        center_ids=sorted(allowed) if allowed is not None else None,
        requested_video_ids=requested,
        checks=list(payload.checks) if payload.checks is not None else None,
    )
    _check_actor(actor, scope, write=True)
    if not allowed and allowed is not None:
        raise MediaRecoveryConflict("access_revoked")
    if requested and _videos(scope).count() != len(requested):
        raise MediaRecoveryConflict("not_found")
    run = MediaRecoveryRun.objects.create(
        requested_by=actor,
        scope=scope.model_dump(mode="json"),
        status=native.media_recovery_run_initial_state(),
    )
    _dispatch_after_commit(run)
    return run


def list_runs(actor: User) -> tuple[MediaRecoveryRunSummary, ...]:
    visible: list[MediaRecoveryRunSummary] = []
    for run in MediaRecoveryRun.objects.filter(requested_by=actor).iterator():
        try:
            _check_actor(actor, run.read_scope(), write=False)
        except MediaRecoveryConflict:
            continue
        visible.append(summary(run))
    return tuple(visible)


def summary(run: MediaRecoveryRun) -> MediaRecoveryRunSummary:
    return MediaRecoveryRunSummary.model_validate(
        {
            "id": run.pk,
            "status": run.status,
            "state_version": run.state_version,
            "plan_digest": run.plan_digest or None,
            "created_at": run.created_at,
            "updated_at": run.updated_at,
        }
    )


def _item_payload(item: MediaRecoveryItem) -> MediaRecoveryItemPayload:
    plan = item.read_plan()
    return MediaRecoveryItemPayload.model_validate(
        {
            **plan.model_dump(mode="json"),
            "id": item.pk,
            "video_id": item.video_id,
            "status": item.status,
            "decision": item.decision or None,
        }
    )


@transaction.atomic
def run_detail(run_id: UUID, actor: User) -> MediaRecoveryRunDetail:
    # Item writers hold this lock, so the version and items describe one revision.
    run = _lock_run(run_id, actor, write=False)
    items = (
        tuple(_item_payload(item) for item in run.items.iterator())
        if run.plan_digest
        else ()
    )
    return MediaRecoveryRunDetail.model_validate(
        {
            **summary(run).model_dump(),
            "items": items,
        }
    )


@transaction.atomic
def choose_actions(
    run_id: UUID, payload: MediaRecoveryDecisionsRequest, actor: User
) -> MediaRecoveryRun:
    run = _lock_run(run_id, actor, write=True)
    if run.status != "awaiting_decision" or run.state_version != payload.state_version:
        raise MediaRecoveryConflict("state_conflict")
    changed = False
    for choice in payload.decisions:
        try:
            item = run.items.get(pk=choice.item_id)
        except MediaRecoveryItem.DoesNotExist as exc:
            raise MediaRecoveryConflict("not_found") from exc
        plan = item.read_plan()
        if choice.action == "blocked" or not any(
            option.action == choice.action for option in plan.options
        ):
            raise MediaRecoveryConflict("option_not_offered")
        status = native.transition_media_recovery_item(
            item.status, MediaRecoveryItemEvent.DECIDE
        )
        if item.decision != choice.action or item.status != status:
            item.decision = choice.action
            item.status = status
            item.save(update_fields=["decision", "status"])
            changed = True
    if changed:
        run.state_version += 1
        run.save(update_fields=["state_version", "updated_at"])
    return run


@transaction.atomic
def queue_apply(
    run_id: UUID, payload: MediaRecoveryApplyRequest, actor: User
) -> MediaRecoveryRun:
    run = _lock_run(run_id, actor, write=True)
    if run.plan_digest != payload.plan_digest:
        raise MediaRecoveryConflict("digest_mismatch")
    if run.status in {"apply_queued", "applying", "completed", "completed_with_blocks"}:
        if run.applied_from_version == payload.state_version:
            return run
        raise MediaRecoveryConflict("state_conflict")
    if run.status != "awaiting_decision" or run.state_version != payload.state_version:
        raise MediaRecoveryConflict("state_conflict")
    if not run.items.filter(status="decided").exists():
        raise MediaRecoveryConflict("decision_required")
    run.applied_from_version = payload.state_version
    _advance(run, MediaRecoveryRunEvent.QUEUE_APPLY)
    _dispatch_after_commit(run)
    return run


@transaction.atomic
def cancel_run(run_id: UUID, actor: User) -> MediaRecoveryRun:
    run = _lock_run(run_id, actor, write=True)
    _advance(run, MediaRecoveryRunEvent.CANCEL)
    return run


@transaction.atomic
def _claim(run_id: UUID, token: UUID) -> MediaRecoveryRun | None:
    run = MediaRecoveryRun.objects.select_for_update().get(pk=run_id)
    match run.status:
        case "planning_queued":
            _advance(run, MediaRecoveryRunEvent.START_PLANNING, claim=token)
            run.items.all().delete()
        case "apply_queued":
            _advance(run, MediaRecoveryRunEvent.START_APPLY, claim=token)
        case _:
            return None
    return run


def _owned_run(run_id: UUID, token: UUID) -> MediaRecoveryRun:
    run = MediaRecoveryRun.objects.select_for_update().get(pk=run_id)
    if run.claim_token != token:
        raise MediaRecoveryConflict("state_conflict")
    return run


def _heartbeat(run: MediaRecoveryRun) -> None:
    run.updated_at = timezone.now()
    run.save(update_fields=["updated_at"])


def _plan(run: MediaRecoveryRun, token: UUID) -> None:
    from endoreg_db.services.media.recovery.executor import plan_video

    scope = run.read_scope()
    digest = native.StreamingSha256()
    for video in _videos(scope).iterator(chunk_size=32):
        plan = plan_video(video, scope=scope)
        digest.update(f"{video.pk}:{plan.plan_digest}\n".encode("ascii"))
        with transaction.atomic():
            owner = _owned_run(run.pk, token)
            # jsonfield-write-guard: validated -- plan_video validates the frozen MediaRecoveryPlan and each nested finding.
            MediaRecoveryItem.objects.bulk_create(
                MediaRecoveryItem(
                    run=owner,
                    video_id=video.pk,
                    finding=finding.finding,
                    status=native.media_recovery_item_initial_state(),
                    plan_digest=plan.plan_digest,
                    plan=finding.model_dump(mode="json"),
                )
                for finding in plan.findings
            )
            _heartbeat(owner)
    with transaction.atomic():
        owner = _owned_run(run.pk, token)
        owner.plan_digest = digest.hexdigest()
        _advance(owner, MediaRecoveryRunEvent.FINISH_PLANNING)


def _apply(run: MediaRecoveryRun, token: UUID) -> None:
    from endoreg_db.services.media.recovery.executor import finish_quarantine_item

    item_ids = run.items.filter(status__in=["decided", "applying"]).values_list(
        "pk", flat=True
    )
    for item_id in item_ids.iterator(chunk_size=32):
        with transaction.atomic():
            owner = _owned_run(run.pk, token)
            scope = owner.read_scope()
            _check_actor(owner.requested_by, scope, write=True)
            item = owner.items.select_for_update().get(pk=item_id)
            if item.status == "decided":
                _apply_single_item(item, owner, scope)
            pending_quarantine = (
                item.status == "applying" and item.decision == "quarantine"
            )
            _heartbeat(owner)
        if pending_quarantine:
            # The reservation and applying state must commit before any rename.
            with transaction.atomic():
                owner = _owned_run(run.pk, token)
                _check_actor(owner.requested_by, owner.read_scope(), write=True)
                item = owner.items.select_for_update().get(pk=item_id)
                if not finish_quarantine_item(item, actor=owner.requested_by):
                    # An interrupted two-phase filesystem operation has a
                    # durable receipt. Keep it resumable by the next beat tick.
                    _advance(owner, MediaRecoveryRunEvent.RECOVER_APPLY)
                    return
                _heartbeat(owner)
    with transaction.atomic():
        owner = _owned_run(run.pk, token)
        blocked = owner.items.exclude(decision="").exclude(status="applied").exists()
        _advance(
            owner,
            MediaRecoveryRunEvent.COMPLETE_WITH_BLOCKS
            if blocked
            else MediaRecoveryRunEvent.COMPLETE,
        )


def _apply_single_item(
    item: MediaRecoveryItem,
    owner: MediaRecoveryRun,
    scope: RecoveryRunScope,
) -> None:
    # The per-video lock uses the same ownership boundary as media deletion and
    # lease acquisition. Reading under scope also catches a changed center.
    video = _videos(scope).select_for_update().filter(pk=item.video_id).first()
    decision = _DECISION.validate_python(item.decision)
    from endoreg_db.services.media.recovery.executor import execute_item

    execute_item(
        item, actor=owner.requested_by, video=video, decision=decision, scope=scope
    )


def run_worker(run_id: UUID, token: UUID) -> str:
    run = _claim(run_id, token)
    if run is None:
        return MediaRecoveryRun.objects.get(pk=run_id).status
    _check_actor(run.requested_by, run.read_scope(), write=True)
    if run.status == "planning":
        _plan(run, token)
    else:
        _apply(run, token)
    return MediaRecoveryRun.objects.get(pk=run_id).status


def mark_worker_failure(run_id: UUID, token: UUID) -> None:
    with transaction.atomic():
        owner = (
            MediaRecoveryRun.objects.select_for_update()
            .filter(pk=run_id, claim_token=token)
            .first()
        )
        if owner is not None:
            _advance(owner, MediaRecoveryRunEvent.FAIL)


def recover_stale_runs() -> int:
    cutoff = timezone.now() - _STALE_GRACE
    stale = MediaRecoveryRun.objects.filter(
        status__in=["planning", "applying"], updated_at__lt=cutoff
    )
    recovered = 0
    for run_id in stale.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            run = stale.select_for_update(skip_locked=True).filter(pk=run_id).first()
            if run is None:
                continue
            _advance(
                run,
                MediaRecoveryRunEvent.RECOVER_PLANNING
                if run.status == "planning"
                else MediaRecoveryRunEvent.RECOVER_APPLY,
            )
            _dispatch_after_commit(run)
            recovered += 1
    queued = MediaRecoveryRun.objects.filter(
        status__in=["planning_queued", "apply_queued"],
        updated_at__lt=timezone.now() - _REDISPATCH_DELAY,
    )
    for run_id in queued.values_list("pk", flat=True).iterator():
        if queued.filter(pk=run_id).update(updated_at=timezone.now()):
            _dispatch(run_id)
            recovered += 1
    return recovered
