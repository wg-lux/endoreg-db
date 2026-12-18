# endoreg_db/services/runtime/polling_coordinator.py

import logging
import threading
from datetime import datetime
from collections.abc import Callable
from typing import Any, Literal, Optional, cast

from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db import endoreg_rust_backend as native

logger = logging.getLogger(__name__)


class PollingCoordinator:
    """Process-local request hints. Clinical publication requires durable ownership."""

    _lock = threading.Lock()
    _processing = {
        kind: LocMemCache(f"endoreg.polling.{kind}", {}) for kind in ("video", "pdf")
    }
    LAST_CHECK_PREFIX = "polling_last_check:"
    PROCESSING_TIMEOUT = 300
    CHECK_COOLDOWN = 10

    @classmethod
    def acquire_processing_lock(
        cls,
        file_id: int,
        file_type: str = "video",
        timeout: Optional[int] = None,
        *,
        owner: int | None = None,
    ) -> bool:
        with cls._lock:
            return bool(
                cls._processing[file_type].add(
                    str(file_id),
                    owner if owner is not None else threading.get_ident(),
                    cls.PROCESSING_TIMEOUT if timeout is None else timeout,
                )
            )

    @classmethod
    def release_processing_lock(
        cls, file_id: int, file_type: str = "video", *, owner: int | None = None
    ) -> bool:
        """A context that timed out cannot clear a successor's hint."""
        with cls._lock:
            store = cls._processing[file_type]
            if store.get(str(file_id)) != (
                owner if owner is not None else threading.get_ident()
            ):
                return False
            return bool(store.delete(str(file_id)))

    @classmethod
    def is_processing_locked(cls, file_id: int, file_type: str = "video") -> bool:
        return cls._processing[file_type].get(str(file_id)) is not None

    @classmethod
    def can_check_status(cls, file_id: int, file_type: str = "video") -> bool:
        """
        Check if enough time has passed since last status check to prevent spam.

        Args:
            file_id: ID of the media file
            file_type: Type of media (video, pdf)

        Returns:
            True if status check is allowed, False if still in cooldown
        """
        remaining = cls._status_check_cooldown(file_id, file_type)
        if remaining is None:
            cls._record_status_check(file_id, file_type)
            return True
        logger.debug(
            f"Status check cooldown active for {file_type}:{file_id}, {remaining[0]:.1f}s remaining"
        )
        return False

    @classmethod
    def get_remaining_cooldown_seconds(
        cls, file_id: int, file_type: str = "video"
    ) -> int:
        """
        Get the remaining cooldown seconds for a status check.

        Args:
            file_id: ID of the media file
            file_type: Type of media (video, pdf)

        Returns:
            Remaining cooldown in seconds (0 if no cooldown active)
        """
        remaining = cls._status_check_cooldown(file_id, file_type)
        return remaining[1] if remaining is not None else 0

    @classmethod
    def _status_check_cooldown(
        cls, file_id: int, file_type: str
    ) -> tuple[float, int] | None:
        last_check = cache.get(f"{cls.LAST_CHECK_PREFIX}{file_type}:{file_id}")
        if last_check is None:
            return None
        # Older cache entries also used the ISO 8601 UTC suffix.
        last_check_time = datetime.fromisoformat(last_check.replace("Z", "+00:00"))
        elapsed = timezone.now() - last_check_time
        return native.polling_cooldown_remaining(
            elapsed.days, elapsed.seconds, elapsed.microseconds, cls.CHECK_COOLDOWN
        )

    @classmethod
    def _record_status_check(cls, file_id: int, file_type: str = "video") -> None:
        """Record the time of a status check"""
        cache_key = f"{cls.LAST_CHECK_PREFIX}{file_type}:{file_id}"
        cache.set(cache_key, timezone.now().isoformat(), cls.CHECK_COOLDOWN + 5)

    @classmethod
    def get_processing_locks_info(cls) -> dict[str, Any]:
        return {
            "coordinator_status": "active",
            "config": {
                "processing_timeout": cls.PROCESSING_TIMEOUT,
                "check_cooldown": cls.CHECK_COOLDOWN,
            },
            "note": "Processing hints cover this application process only.",
        }

    @classmethod
    def clear_all_locks(cls, file_type: Optional[str] = None) -> int:
        """Clear only requested hints. Django does not report a deletion count."""
        with cls._lock:
            if file_type is None:
                for store in cls._processing.values():
                    store.clear()
            elif file_type in cls._processing:
                cls._processing[file_type].clear()
            else:
                return 0
            return -1


# Decorator for views that need processing coordination
def processing_coordination(
    file_id_param: str = "file_id",
    file_type: str = "video",
) -> Callable[[Callable[..., Response]], Callable[..., Response]]:
    """
    Decorator to add automatic processing coordination to views.

    Args:
        file_id_param: Name of the parameter containing file ID
        file_type: Type of media file
    """

    def decorator(view_func: Callable[..., Response]) -> Callable[..., Response]:
        def wrapper(
            request: Request,
            *args: object,
            **kwargs: object,
        ) -> Response:
            # Extract file_id from kwargs or request
            file_id_value = kwargs.get(file_id_param)
            if file_id_value is None:
                request_data = getattr(request, "data", {})
                if isinstance(request_data, dict):
                    request_data_dict = cast(dict[str, object], request_data)
                    file_id_value = request_data_dict.get(file_id_param)

            file_id: int | None
            if isinstance(file_id_value, int):
                file_id = file_id_value
            elif isinstance(file_id_value, str):
                try:
                    file_id = int(file_id_value)
                except ValueError:
                    file_id = None
            else:
                file_id = None

            if file_id is None:
                logger.error(
                    f"No {file_id_param} found in request for processing coordination"
                )
                from rest_framework import status

                return Response(
                    {"error": f"Missing {file_id_param} parameter"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Check if processing is already locked
            if PollingCoordinator.is_processing_locked(file_id, file_type):
                from rest_framework import status

                return Response(
                    {"detail": "File is currently being processed by another request"},
                    status=status.HTTP_409_CONFLICT,
                )

            # Proceed with the view
            return view_func(request, *args, **kwargs)

        return cast(Callable[..., Response], wrapper)

    return decorator


# Context manager for automatic lock management
class ProcessingLockContext:
    """
    Context manager for automatic processing lock acquisition and release.

    Usage:
        with ProcessingLockContext(file_id, "video") as lock:
            if lock.acquired:
                # Perform processing
                pass
            else:
                # Handle lock acquisition failure
                pass
    """

    def __init__(
        self, file_id: int, file_type: str = "video", timeout: Optional[int] = None
    ):
        self.file_id = file_id
        self.file_type = file_type
        self.timeout = timeout
        self.acquired = False

    def __enter__(self) -> "ProcessingLockContext":
        self.acquired = PollingCoordinator.acquire_processing_lock(
            self.file_id, self.file_type, self.timeout, owner=id(self)
        )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> Literal[False]:
        if self.acquired:
            PollingCoordinator.release_processing_lock(
                self.file_id, self.file_type, owner=id(self)
            )
        return False  # Don't suppress exceptions
