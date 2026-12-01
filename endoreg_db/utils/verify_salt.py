from __future__ import annotations

from endoreg_db import endoreg_rust_backend as native


def validate_identity_salt(raw_value: object) -> str:
    """Validate strength while preserving the exact configured UTF-8 key text."""
    if not isinstance(raw_value, (str, bytes)):
        raise ValueError("Identity salt must be UTF-8 text or bytes.")
    try:
        value = raw_value.decode("utf-8") if isinstance(raw_value, bytes) else raw_value
    except UnicodeError:
        raise ValueError("Identity salt must be UTF-8 text or bytes.") from None
    native.validate_identity_salt_strength(value)
    return value
