from __future__ import annotations

from endoreg_db import endoreg_rust_backend as native

ENDOREG_API_PREFIX = "/endoreg-api/"
ENDOREG_API_COMPATIBILITY_PREFIX = "/api/"
DTYPES_API_PREFIX = "/dtypes-api/"


def normalize_public_prefix(prefix: str) -> str:
    return native.normalize_api_url_prefix(prefix, False)


def django_path_prefix(prefix: str) -> str:
    return native.normalize_api_url_prefix(prefix, True)


def build_prefixed_path(prefix: str, relative_path: str) -> str:
    return native.build_prefixed_api_url(prefix, relative_path)


def endoreg_api_path(relative_path: str) -> str:
    return build_prefixed_path(ENDOREG_API_PREFIX, relative_path)


def dtypes_api_path(relative_path: str) -> str:
    return build_prefixed_path(DTYPES_API_PREFIX, relative_path)
