"""Database clock, native ownership adapters and worker-local lease renewal."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self, TypeVar
from uuid import UUID

from django.db import close_old_connections, connection, connections
from django.db.models import Model, QuerySet
from django.db.models.functions import Now

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.endoreg_rust_backend import propose_lease_claim as _native_claim
from endoreg_db.services.jobs.error_handling import database_recovery_reason

_Model = TypeVar("_Model", bound=Model)


class LeaseVerdict(StrEnum):
    MISSING = "missing"
    EXPIRED = "expired"
    LIVE = "live"
    FREE = "free"
    TAKEOVER = "takeover"
    HANDOFF = "handoff"
    BUSY = "busy"
    OWNED = "owned"
    STALE = "stale"


def _remaining(expires_at: datetime | None, now: datetime) -> int | None:
    if expires_at is None:
        return None
    return (expires_at - now) // timedelta(microseconds=1)


def lease_phase(expires_at: datetime | None, now: datetime) -> LeaseVerdict:
    return LeaseVerdict(
        native.decide_lease(_remaining(expires_at, now), None, None, None, False)
    )


def propose_lease_claim(
    owner: str | UUID | None,
    token: int,
    expires_at: datetime | None,
    now: datetime,
    reservation: str | None = None,
) -> tuple[LeaseVerdict, int | None]:
    """The native proposal has no next fence when the locked row is busy."""
    verdict, next_fence = _native_claim(
        _remaining(expires_at, now), str(owner or ""), token, reservation
    )
    return LeaseVerdict(verdict), next_fence


def claim_lease(
    owner: str | UUID | None,
    token: int,
    expires_at: datetime | None,
    now: datetime,
    reservation: str | None = None,
) -> LeaseVerdict:
    """Verdict-only interface for consumers that do not persist a claim."""
    return propose_lease_claim(owner, token, expires_at, now, reservation)[0]


def fence_matches(
    current_token: int,
    expected_token: int,
    current_owner: str | UUID | None = None,
    expected_owner: str | UUID | None = None,
) -> bool:
    return (
        native.decide_lease(
            None,
            (str(current_owner or ""), current_token, ""),
            (str(expected_owner or ""), expected_token, ""),
            None,
            True,
        )
        == LeaseVerdict.OWNED
    )


def lease_owner_present(owner: str, *, execution_only: bool = False) -> bool:
    return native.lease_owner_present(owner, execution_only)


def heartbeat_interval(lifetime: float) -> float:
    return native.heartbeat_interval(lifetime, True)


def database_now(subject: QuerySet[_Model]) -> datetime:
    """Read the database clock for exactly one existing ownership subject."""
    value: object = (
        subject.annotate(database_now=Now())
        .values_list("database_now", flat=True)
        .get()
    )
    if not isinstance(value, datetime):
        raise RuntimeError("Database did not return a typed current timestamp")
    return value


def owns_live_lease(
    *,
    current_owner: str | UUID | None,
    expected_owner: str | UUID | None,
    current_token: int | None,
    expected_token: int | None,
    expires_at: datetime | None,
    now: datetime,
    current_attempt: UUID | None = None,
    expected_attempt: UUID | None = None,
) -> bool:
    return (
        native.decide_lease(
            _remaining(expires_at, now),
            (str(current_owner or ""), current_token, str(current_attempt or "")),
            (str(expected_owner or ""), expected_token, str(expected_attempt or "")),
            None,
            False,
        )
        == LeaseVerdict.OWNED
    )


class LeaseHeartbeat:
    """Renew on a worker connection; surface failure before the next mutation.

    Connection cleanup belongs to the renewal
    thread, never to the caller. Domain callbacks retain cancellation checks,
    structured events, and their own ownership-loss exception types.
    """

    def __init__(
        self,
        *,
        renew: Callable[[], None],
        lost_error: type[RuntimeError],
        name: str,
        interval_seconds: float,
        on_failure: Callable[[BaseException], None] | None = None,
        require_committed_claim: bool = True,
        failure_message: str = "Import heartbeat failed",
    ) -> None:
        self._require_committed_claim = require_committed_claim
        self._failure_message = failure_message
        self._renew = renew
        self._lost_error = lost_error
        self._on_failure = on_failure
        self._interval_seconds = native.heartbeat_interval(interval_seconds, False)
        self._failure: BaseException | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def __enter__(self) -> Self:
        self.start()
        return self

    def start(self) -> None:
        if self._require_committed_claim and not connection.get_autocommit():
            raise RuntimeError(
                "Import heartbeat requires autocommit; an outer transaction "
                "hides the lease from the renewal connection."
            )
        self._thread.start()

    def check(self) -> None:
        failure = self._failure
        propagate = native.heartbeat_failure(
            failure is not None,
            failure is not None and database_recovery_reason(failure) is not None,
        )
        if propagate is None:
            return
        assert failure is not None
        if propagate:
            raise failure
        raise self._lost_error(self._failure_message) from failure

    def guard(self) -> None:
        self.check()
        self._renew()
        self.check()

    def stop(self, *, timeout: float | None = None) -> None:
        # A warm shutdown is not a release. Join any in-flight database write.
        self._stop.set()
        if self._thread.ident is None:
            return
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            raise RuntimeError("Heartbeat did not stop; lease retained.")

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.stop()

    def _run(self) -> None:
        try:
            close_old_connections()
            while not self._stop.wait(self._interval_seconds):
                if not connection.get_autocommit():
                    raise RuntimeError(
                        "Heartbeat worker requires an autocommit connection"
                    )
                self._renew()
        except BaseException as exc:
            self._failure = exc
            if self._on_failure is not None:
                self._on_failure(exc)
        finally:
            connections.close_all()


# Compatibility for import adapters and downstream callers.
ImportLeaseHeartbeat = LeaseHeartbeat
