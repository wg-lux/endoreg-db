"""Typed Python event mirrors of the native media recovery reducers."""

from enum import StrEnum


class MediaRecoveryRunEvent(StrEnum):
    START_PLANNING = "start_planning"
    FINISH_PLANNING = "finish_planning"
    QUEUE_APPLY = "queue_apply"
    START_APPLY = "start_apply"
    COMPLETE = "complete"
    COMPLETE_WITH_BLOCKS = "complete_with_blocks"
    FAIL = "fail"
    CANCEL = "cancel"
    RECOVER_PLANNING = "recover_planning"
    RECOVER_APPLY = "recover_apply"


class MediaRecoveryItemEvent(StrEnum):
    DECIDE = "decide"
    START_APPLY = "start_apply"
    APPLIED = "applied"
    DEFERRED = "deferred"
    BLOCKED = "blocked"
    DRIFTED = "drifted"
    FAIL = "fail"
    RECOVER_APPLY = "recover_apply"
