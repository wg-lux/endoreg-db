# endoreg_db/utils/web/nginx_accel.py

from __future__ import annotations

from pathlib import Path

from django.http import HttpResponse
from lx_dtypes.models.contracts.nginx_accel import (
    NginxAccelResponseHeadersPayload,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.config.env import get_protected_media_url
from endoreg_db.config.env import nginx_offload_enabled as env_nginx_offload_enabled
from endoreg_db.utils.paths import (
    normalize_protected_media_relative_path,
    to_protected_media_relative,
)
from endoreg_db.utils.storage_streaming import add_cors_headers


def nginx_protected_url() -> str:
    return get_protected_media_url()


def nginx_offload_enabled() -> bool:
    return env_nginx_offload_enabled()


def build_nginx_accel_response(
    *,
    protected_relative_path: str,
    content_type: str,
    filename: str | None = None,
    disposition: str | None = None,
    frontend_origin: str | None = None,
    buffering: str = "no",
    accept_ranges: bool = True,
) -> HttpResponse:
    safe_relative_path = normalize_protected_media_relative_path(
        protected_relative_path
    )
    redirect, ranges, content_disposition = native.nginx_accel_header_values(
        nginx_protected_url(),
        safe_relative_path,
        (filename, disposition, accept_ranges),
    )
    headers = NginxAccelResponseHeadersPayload.model_validate(
        {
            "content_type": content_type,
            "x_accel_redirect": redirect,
            "x_accel_buffering": buffering,
            "accept_ranges": ranges,
            "content_disposition": content_disposition,
        }
    )
    response: HttpResponse = HttpResponse()
    response["Content-Type"] = headers.content_type
    response["X-Accel-Redirect"] = headers.x_accel_redirect
    response["X-Accel-Buffering"] = headers.x_accel_buffering
    if headers.accept_ranges is not None:
        response["Accept-Ranges"] = "bytes"
    if headers.content_disposition is not None:
        response["Content-Disposition"] = headers.content_disposition
    if frontend_origin is not None:
        response = add_cors_headers(response, frontend_origin)
    return response


def build_nginx_accel_response_for_path(
    *,
    path: Path,
    content_type: str,
    filename: str | None = None,
    disposition: str | None = None,
    frontend_origin: str | None = None,
    buffering: str = "no",
    accept_ranges: bool = True,
) -> HttpResponse:
    relative_path = to_protected_media_relative(path.resolve())
    return build_nginx_accel_response(
        protected_relative_path=str(relative_path),
        content_type=content_type,
        filename=filename,
        disposition=disposition,
        frontend_origin=frontend_origin,
        buffering=buffering,
        accept_ranges=accept_ranges,
    )
