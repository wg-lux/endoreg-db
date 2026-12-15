"""Receiver for authenticated peers. Browser credentials never authorize publication."""

from collections.abc import Sequence
from typing import cast

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.core.exceptions import ValidationError as ModelValidationError
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.openapi import OpenApiAPIView
from endoreg_db.services.hub.transfers import authenticate_network_node
from endoreg_db.services.studies.vocabulary import MAX_VOCABULARY_BYTES
from endoreg_db.services.studies.vocabulary_publication import (
    StudyVocabularyPublication,
    VocabularyConflict,
    receive_vocabulary,
)
from endoreg_db.views.media.table_mappings import TableImportPermission


def _publisher(request: Request) -> NetworkNode:
    allowed = getattr(settings, "LX_STUDY_VOCABULARY_PUBLISHERS", ())
    key = request.headers.get("X-Network-Node-Key", "")
    meta = getattr(settings, "ENDOREG_HUB_TRANSFER_MTLS_META_KEY", "")
    expected = getattr(settings, "ENDOREG_HUB_TRANSFER_MTLS_META_VALUE", "")
    if (
        not isinstance(allowed, (tuple, list))
        or not key
        or key not in allowed
        or not request.is_secure()
        or getattr(settings, "ENDOREG_HUB_TRANSFER_REQUIRE_MTLS", False) is not True
        or not meta
        or not expected
        or request.META.get(meta) != expected
        or request.META.get("HTTP_X_STUDY_VOCABULARY_VERIFIED") != "SUCCESS"
    ):
        raise PermissionDenied("Unauthorized vocabulary publisher.")
    node = authenticate_network_node(
        source_node_key=key,
        provided_node_key=key,
        provided_secret=request.headers.get("X-Network-Node-Secret"),
    )
    if node is None or node.role not in {
        NetworkNode.Role.CENTRAL_HUB,
        NetworkNode.Role.SITE_NODE,
    }:
        raise PermissionDenied("Unauthorized vocabulary publisher.")
    return node


class StudyVocabularyReceiveView(OpenApiAPIView):
    authentication_classes: Sequence[type[BaseAuthentication]] = ()
    permission_classes = [AllowAny]
    parser_classes = [JSONParser]

    def post(self, request: Request) -> Response:
        publisher = _publisher(request)
        length = request.headers.get("Content-Length", "")
        if (
            not length.isascii()
            or not length.isdecimal()
            or len(length) > 10
            or int(length) > MAX_VOCABULARY_BYTES
        ):
            return Response({"detail": "Invalid publication size."}, status=413)
        try:
            publication = StudyVocabularyPublication.model_validate(request.data)
            if publication.source_node_key != publisher.node_key:
                raise PermissionDenied("Unauthorized vocabulary publisher.")
            result = receive_vocabulary(publisher, publication)
        except VocabularyConflict:
            return Response(
                {"detail": "Conflicting vocabulary publication."}, status=409
            )
        except ValueError:
            return Response({"detail": "Invalid vocabulary publication."}, status=400)
        except ImproperlyConfigured:
            return Response({"detail": "Host vocabulary unavailable."}, status=503)
        return Response(
            result.model_dump(mode="json"),
            headers={"Cache-Control": "private, no-store"},
        )


class StudyVocabularyConflictView(OpenApiAPIView):
    permission_classes = [IsAuthenticated, TableImportPermission]
    parser_classes = [JSONParser]

    def get(self, request: Request) -> Response:
        from endoreg_db.services.studies.vocabulary_review import pending_reviews

        try:
            rows = pending_reviews(cast(User, request.user))
        except PermissionError as exc:
            raise PermissionDenied() from exc
        except (ValueError, ModelValidationError):
            return Response({"detail": "Cannot verify vocabulary changes."}, status=409)
        return Response(rows, headers={"Cache-Control": "private, no-store"})

    def post(self, request: Request) -> Response:
        from endoreg_db.services.studies.vocabulary_review import resolve_review

        try:
            result = resolve_review(cast(User, request.user), request.data)
        except PermissionError as exc:
            raise PermissionDenied() from exc
        except VocabularyConflict:
            return Response(
                {"detail": "Review has changed. Refresh and retry."}, status=409
            )
        except (ValueError, ModelValidationError):
            return Response({"detail": "Invalid vocabulary decisions."}, status=400)
        return Response(result, headers={"Cache-Control": "private, no-store"})
