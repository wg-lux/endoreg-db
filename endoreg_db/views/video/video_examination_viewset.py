"""Compatibility for downstream imports only. No project URL mounts this view."""

from rest_framework import status, viewsets
from rest_framework.response import Response


class VideoExaminationViewSet(viewsets.ViewSet):
    """Retired video IDs cannot substitute for authorized patient IDs."""

    def _retired(self, *_args: object, **_kwargs: object) -> Response:
        return Response(
            {
                "detail": "Video examinations are retired. Use PatientExaminationViewSet."
            },
            status=status.HTTP_410_GONE,
        )

    list = retrieve = by_video = create = update = partial_update = destroy = _retired
