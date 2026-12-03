"""Private WSGI application for the gateway's Unix-socket handoff."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from typing import BinaryIO, Literal, cast
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from django.conf import settings
from django.core.wsgi import get_wsgi_application
from django.http import JsonResponse
from pydantic import BaseModel, ConfigDict, Field

from endoreg_db.utils.paths import get_runtime_paths

_GATEWAY_ROUTE = re.compile(
    r"/api/media/hub/transfers/([A-Za-z0-9][A-Za-z0-9._:-]{0,254})/media/staged/"
)
_CONTENT_TYPE = "application/octet-stream"
_MAX_CONTROL_BYTES = 16 * 1024
GATEWAY_MEDIA_META_KEY = "endoreg.gateway_media"


@dataclass(frozen=True)
class GatewayMedia:
    stream: BinaryIO
    ciphertext_sha256: str


class _StagedUpload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    transfer_key: str
    source_node_key: str
    media_role: Literal["processed"]
    envelope: str = Field(min_length=1, max_length=4096)
    staged_name: str = Field(pattern=r"^hub-[A-Za-z0-9]{24}$")
    ciphertext_size: int = Field(gt=0)
    ciphertext_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _reject(
    start_response: StartResponse, code: str, *, status: int = 400
) -> list[bytes]:
    response = JsonResponse(
        {
            "detail": "Gateway handoff rejected.",
            "rejection_code": code,
            "rejection_phase": "gateway_handoff",
        },
        status=status,
    )
    start_response(f"{status} {response.reason_phrase}", list(response.items()))
    return [response.content]


def _open_stage(upload: _StagedUpload) -> BinaryIO:
    directory = os.open(
        get_runtime_paths().hub_gateway_staging,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    try:
        root_identity = os.fstat(directory)
        root_mode = stat.S_IMODE(root_identity.st_mode)
        if root_mode not in {0o700, 0o2750}:
            raise ValueError("Gateway stage directory permissions are invalid.")
        fd = os.open(
            upload.staged_name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
    finally:
        os.close(directory)

    try:
        identity = os.fstat(fd)
        if (
            not stat.S_ISREG(identity.st_mode)
            or stat.S_IMODE(identity.st_mode)
            != (0o600 if root_mode == 0o700 else 0o640)
            or identity.st_uid != root_identity.st_uid
            or (root_mode == 0o2750 and identity.st_gid != root_identity.st_gid)
            or identity.st_nlink != 1
            or identity.st_size != upload.ciphertext_size
        ):
            raise ValueError(
                "Gateway stage is not a private regular file of the expected size."
            )
        return os.fdopen(fd, "rb")
    except (OSError, ValueError):
        os.close(fd)
        raise


def make_application() -> WSGIApplication:
    """Bind this application only to a dedicated, permission-restricted socket."""
    django_application = get_wsgi_application()

    def application(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> list[bytes]:
        match = _GATEWAY_ROUTE.fullmatch(str(environ.get("PATH_INFO", "")))
        if (
            match is None
            or environ.get("REQUEST_METHOD") != "POST"
            or environ.get("QUERY_STRING")
            or getattr(settings, "ENDOREG_HUB_GATEWAY_REQUIRED", False) is not True
        ):
            return _reject(start_response, "gateway_route_unavailable", status=404)
        if environ.get("CONTENT_TYPE") != "application/json":
            return _reject(start_response, "gateway_handoff_invalid")
        try:
            length = int(str(environ.get("CONTENT_LENGTH", "")))
            if not 0 < length <= _MAX_CONTROL_BYTES:
                raise ValueError("Invalid handoff length.")
            source = cast(BinaryIO, environ["wsgi.input"])
            control = source.read(length)
            if len(control) != length:
                raise ValueError("Incomplete handoff record.")
            upload = _StagedUpload.model_validate_json(control)
            if (
                upload.transfer_key != match.group(1)
                or upload.source_node_key != environ.get("HTTP_X_NETWORK_NODE_KEY")
                or upload.source_node_key
                != environ.get("HTTP_X_HUB_GATEWAY_CLIENT_IDENTITY")
                or len(upload.envelope.encode("utf-8")) > 4096
            ):
                raise ValueError("Gateway handoff identity is invalid.")
        except (KeyError, ValueError):
            return _reject(start_response, "gateway_handoff_invalid")

        try:
            stream = _open_stage(upload)
        except (OSError, ValueError):
            return _reject(start_response, "gateway_stage_invalid")
        with stream:
            environ.update(
                {
                    "PATH_INFO": match.group(0).removesuffix("staged/"),
                    "CONTENT_TYPE": _CONTENT_TYPE,
                    "CONTENT_LENGTH": str(upload.ciphertext_size),
                    "wsgi.url_scheme": "https",
                    "wsgi.input": stream,
                    "HTTP_X_HUB_MEDIA_ROLE": upload.media_role,
                    "HTTP_X_HUB_MEDIA_ENVELOPE": upload.envelope,
                    GATEWAY_MEDIA_META_KEY: GatewayMedia(
                        stream, upload.ciphertext_sha256
                    ),
                }
            )
            # The transfer endpoint returns a bounded JSON response.
            response = django_application(environ, start_response)
            try:
                return list(response)
            finally:
                response.close()

    return application
