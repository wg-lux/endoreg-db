from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from django.db import DatabaseError, transaction
from django.utils import timezone

from endoreg_db.config.env import get_celery_audit_ledger_integrity_interval_seconds
from endoreg_db.models.state.audit_ledger import (
    AuditIntegrityStatus,
    AuditLedger,
    LedgerHead,
)
from endoreg_db.utils.structured_logging import emit_structured_event

logger = logging.getLogger(__name__)


def _result(row: AuditIntegrityStatus, source: str) -> dict[str, Any]:
    if row.error:
        status = "error"
    elif row.verified is None:
        status = "unknown"
    elif not row.verified:
        status = "failed"
    else:
        status = "verified"
    return {
        "status": status,
        "verified": status == "verified",
        "checked_at": row.checked_at.isoformat() if row.checked_at else None,
        "entry_count": row.entry_count,
        "error": row.error,
        "source": source,
        "ledger_head_hash": row.ledger_head_hash,
        "last_entry_id": str(row.last_entry_id) if row.last_entry_id else None,
    }


def get_audit_ledger_integrity_status() -> dict[str, Any]:
    """Read the last committed scan. Never scan or acquire a writer lock here."""
    try:
        return _read_observation()
    except DatabaseError as exc:
        error = type(exc).__name__
        emit_structured_event(
            logger, "audit_ledger.status_unavailable", level=logging.ERROR, error=error
        )
        return _result(AuditIntegrityStatus(error=error), "unavailable")


def _read_observation() -> dict[str, Any]:
    row = AuditIntegrityStatus.objects.filter(pk=1).first()
    if row is not None and row.verified is not True:
        return _result(row, "database")

    head = LedgerHead.objects.filter(pk=1).first()
    digest = head.current_hash if head else "0" * 64
    last_id = head.last_entry_id if head else None
    if row is None:
        return _result(
            AuditIntegrityStatus(ledger_head_hash=digest, last_entry_id=last_id),
            "default",
        )

    result = _result(row, "database")
    max_age = timedelta(
        seconds=2 * get_celery_audit_ledger_integrity_interval_seconds()
    )
    if (
        not row.checked_at
        or not timedelta() <= timezone.now() - row.checked_at <= max_age
    ):
        result.update(status="unknown", verified=False, source="stale")
    elif (row.ledger_head_hash, row.last_entry_id) != (digest, last_id):
        result.update(status="unknown", verified=False, source="head_changed")
    return result


def public_audit_integrity_status() -> dict[str, Any]:
    """Only expose the verification outcome and observation time to browsers."""
    result = get_audit_ledger_integrity_status()
    return {key: result[key] for key in ("status", "verified", "checked_at", "source")}


@transaction.atomic
def refresh_audit_ledger_integrity_status(
    *, skip_locked: bool = False
) -> dict[str, Any]:
    """Serialize scans across workers. Publish the observation with the transaction."""
    AuditIntegrityStatus.objects.get_or_create(pk=1)
    row = (
        AuditIntegrityStatus.objects.select_for_update(skip_locked=skip_locked)
        .filter(pk=1)
        .first()
    )
    if row is None:
        return {**get_audit_ledger_integrity_status(), "source": "skipped_locked"}
    try:
        snapshot = AuditLedger.verify_snapshot()
    except Exception as exc:
        # Keep operational diagnostics free of SQL, clinical data and credentials.
        row.verified = row.entry_count = row.ledger_head_hash = row.last_entry_id = None
        row.error = type(exc).__name__[:100]
        emit_structured_event(
            logger, "audit_ledger.integrity_error", level=logging.ERROR, error=row.error
        )
    else:
        row.verified = snapshot.verified
        row.entry_count = snapshot.entry_count
        row.ledger_head_hash = snapshot.ledger_head_hash
        row.last_entry_id = snapshot.last_entry_id
        row.error = None
        if not snapshot.verified:
            emit_structured_event(
                logger,
                "audit_ledger.integrity_failed",
                level=logging.ERROR,
                entry_count=snapshot.entry_count,
                ledger_head_hash=snapshot.ledger_head_hash,
                last_entry_id=snapshot.last_entry_id,
            )
    row.checked_at = timezone.now()
    row.save()
    return _result(row, "refresh")


def refresh_audit_ledger_integrity_status_once() -> dict[str, Any]:
    """Skip a concurrent refresh without waiting for its full scan."""
    return refresh_audit_ledger_integrity_status(skip_locked=True)
