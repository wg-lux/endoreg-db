from __future__ import annotations

import json
import logging
import re
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from lx_dtypes.models.contracts.json_types import JsonObject, JsonValue

from endoreg_db import endoreg_rust_backend as native

SENSITIVE_KEY_PARTS = (
    "authorization",
    "cookie",
    "credential",
    "csrf",
    "master_key",
    "password",
    "private_key",
    "raw_file_content",
    "raw_media",
    "secret",
    "session",
    "token",
)
MEDIA_FILENAME_RE = re.compile(
    r"\S+\.(?:avi|bin|jpeg|jpg|m4v|mkv|mov|mp4|pdf|png|txt|webm)\b",
    re.IGNORECASE,
)
MAX_LOG_STRING_LENGTH = 512
_request_id: ContextVar[str | None] = ContextVar(
    "structured_log_request_id", default=None
)


@contextmanager
def request_log_context() -> Generator[str, None, None]:
    """Isolate a server-generated identity and restore any enclosing context."""
    request_id = uuid4().hex
    token = _request_id.set(request_id)
    try:
        yield request_id
    finally:
        _request_id.reset(token)


def hash_identifier(value: object) -> str:
    from endoreg_db.utils.hashs import get_bytes_hash

    return get_bytes_hash(str(value).encode("utf-8"))


def path_reference(path: str | Path) -> JsonObject:
    raw_path = str(path)
    suffix = Path(raw_path).suffix.lower()
    return {
        "path_sha256": hash_identifier(raw_path),
        "suffix": suffix or None,
    }


def _is_sensitive_key(key: str | None) -> bool:
    return key is not None and native.structured_log_sensitive_key(
        key, SENSITIVE_KEY_PARTS
    )


def sanitize_log_string(value: str, *, key: str | None = None) -> str:
    return native.redact_structured_log_string(
        value,
        _is_sensitive_key(key),
        MEDIA_FILENAME_RE,
        MAX_LOG_STRING_LENGTH,
        hash_identifier,
    )


def safe_log_value(value: object, *, key: str | None = None) -> JsonValue:
    if _is_sensitive_key(key):
        return "<redacted:sensitive>"
    if isinstance(value, Mapping):
        return safe_log_payload(cast(Mapping[str, object], value))
    if isinstance(value, (list, tuple, set, frozenset)):
        typed_items = cast(
            list[object] | tuple[object, ...] | set[object] | frozenset[object], value
        )
        return [
            safe_log_value(item, key=key)
            for item in native.structured_log_collection_items(typed_items)
        ]
    return native.redact_structured_log_leaf(
        value, key, Path, path_reference, sanitize_log_string
    )


def safe_log_payload(payload: Mapping[str, object]) -> JsonObject:
    return {
        str(key): safe_log_value(value, key=str(key)) for key, value in payload.items()
    }


def emit_structured_event(
    logger: logging.Logger,
    event: str,
    *,
    level: int = logging.INFO,
    message: str | None = None,
    **payload: JsonValue,
) -> None:
    structured_payload = safe_log_payload({"event": event, **payload})
    request_id = _request_id.get()
    if request_id is not None:
        structured_payload["request_id"] = request_id
    structured_message = (
        sanitize_log_string(message, key="message")
        if message
        else (_default_event_message(event, structured_payload))
    )
    log_message = (
        structured_message
        if message
        else json.dumps(
            structured_payload,
            default=str,
            sort_keys=True,
        )
    )
    extra = {
        "structured_event": structured_payload,
        "structured_message": structured_message,
    }
    if level == logging.DEBUG:
        logger.debug(log_message, extra=extra)
    elif level == logging.INFO:
        logger.info(log_message, extra=extra)
    elif level == logging.WARNING:
        logger.warning(log_message, extra=extra)
    elif level == logging.ERROR:
        logger.error(log_message, extra=extra)
    elif level == logging.CRITICAL:
        logger.critical(log_message, extra=extra)
    else:
        logger.log(level, log_message, extra=extra)


def _default_event_message(event: str, payload: Mapping[str, JsonValue]) -> str:
    return native.structured_log_default_message(event, payload)


class StructuredJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: JsonObject = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": sanitize_log_string(record.getMessage(), key="message"),
        }

        structured_event = getattr(record, "structured_event", None)
        if isinstance(structured_event, Mapping):
            structured_payload = safe_log_payload(
                cast(Mapping[str, Any], structured_event)
            )
            payload.update(structured_payload)
            structured_message = getattr(
                record,
                "structured_message",
                _default_event_message(
                    str(structured_payload.get("event") or "structured_event"),
                    structured_payload,
                ),
            )
            payload["message"] = sanitize_log_string(
                str(structured_message),
                key="message",
            )
        else:
            payload.update(self._json_message_payload(record))

        if record.exc_info:
            exc_type = record.exc_info[0]
            exc_value = record.exc_info[1]
            payload["exception"] = {
                "type": exc_type.__name__ if exc_type is not None else None,
                "message": sanitize_log_string(str(exc_value), key="exception"),
            }

        return json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _json_message_payload(record: logging.LogRecord) -> JsonObject:
        message = record.getMessage()
        if not message.startswith("{"):
            return {}
        try:
            parsed = json.loads(message)
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, Mapping):
            return {}
        return safe_log_payload(cast(Mapping[str, Any], parsed))


def build_production_logging_config(
    *,
    root_level: str = "INFO",
    django_level: str = "INFO",
    app_level: str = "INFO",
) -> dict[str, object]:
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "structured_json": {
                "()": "endoreg_db.utils.structured_logging.StructuredJsonFormatter",
            },
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "structured_json",
                "level": root_level,
            },
        },
        "root": {
            "handlers": ["console"],
            "level": root_level,
        },
        "loggers": {
            "django": {
                "handlers": ["console"],
                "level": django_level,
                "propagate": False,
            },
            "django.server": {
                "handlers": ["console"],
                "level": django_level,
                "propagate": False,
            },
            "endoreg_db": {
                "handlers": ["console"],
                "level": app_level,
                "propagate": False,
            },
        },
    }
