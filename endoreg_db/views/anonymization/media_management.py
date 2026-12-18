from __future__ import annotations

import logging
from datetime import datetime, timedelta
from collections.abc import Iterable
from typing import Protocol, cast

from django.db.models import QuerySet
from django.utils import timezone
from pydantic import ValidationError
from rest_framework import status
from rest_framework.decorators import permission_classes
from endoreg_db.openapi import api_view
from rest_framework.request import Request
from rest_framework.response import Response
from endoreg_db.openapi import OpenApiAPIView as APIView

from endoreg_db.models.state.anonymization import (
    AnonymizationPhase,
    AnonymizationState,
    anonymization_phase,
)
from endoreg_db.schemas.case_documents import CaseDocumentMediaType
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.views.access_control import filter_center_scoped_queryset
from lx_dtypes.models.contracts.media_management import (
    MediaManagementCleanupQueryPayload,
    MediaManagementCleanupResultPayload,
    MediaManagementForceRemoveResponsePayload,
    MediaManagementItemPayload,
    MediaManagementResetStatusResponsePayload,
    MediaManagementSummaryPayload,
)

logger = logging.getLogger(__name__)
DELETION_BLOCKED_DETAIL = (
    "Media deletion is blocked by active processing or unresolved storage ownership"
)


class _VideoRecord(Protocol):
    id: int
    original_file_name: str | None
    uploaded_at: datetime
    raw_video_hash: str

    def delete(self) -> None: ...


def _scoped[M: (VideoFile, RawPdfFile)](
    request: Request, model: type[M]
) -> QuerySet[M]:
    return filter_center_scoped_queryset(
        queryset=model.objects.all(), user=request.user
    )


class MediaManagementView(APIView):
    permission_classes = [PolicyPermission]

    def get(self, request: Request) -> Response:
        try:
            return Response(self._get_status_overview())
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.exception("Error getting media status overview: %s", exc)
            return Response(
                {"error": "Failed to get status overview"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def delete(self, request: Request) -> Response:
        try:
            query = MediaManagementCleanupQueryPayload.model_validate(
                {
                    "cleanup_type": request.query_params.get("type", "unfinished"),
                    "force": str(request.query_params.get("force", "false")).lower()
                    == "true",
                    "media_type": request.query_params.get("file_type", "all"),
                    "file_id": request.query_params.get("file_id"),
                }
            )
        except ValidationError:
            return Response(
                {"detail": "Invalid media cleanup parameters"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if "file_id" in request.query_params and (
            query.file_id is None or query.file_id < 1 or query.media_type == "all"
        ):
            return Response(
                {"detail": "A positive file ID and explicit media type are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if query.media_type == "pdf" and query.file_id is None:
            return Response(
                {"detail": "PDF cleanup requires a file ID"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            result = self._perform_cleanup(query)
            return Response(result.model_dump(mode="python"))
        except (VideoFile.DoesNotExist, RawPdfFile.DoesNotExist):
            return Response(
                {"detail": "File not found"}, status=status.HTTP_404_NOT_FOUND
            )
        except (ValueError, MediaOperationDeferred):
            return Response(
                {"detail": DELETION_BLOCKED_DETAIL},
                status=status.HTTP_409_CONFLICT,
            )
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.exception("Error during media cleanup: %s", exc)
            return Response(
                {"error": "Cleanup operation failed"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def _get_status_overview(self) -> dict[str, object]:
        video_stats = self._get_video_stats()
        pdf_stats = self._get_pdf_stats()
        stale_threshold = timezone.now() - timedelta(hours=2)
        stale_videos = (
            _scoped(self.request, VideoFile)
            .filter(
                uploaded_at__lt=stale_threshold,
                state__frames_extracted=True,
                state__sensitive_meta_processed=False,
            )
            .count()
        )
        return {
            "videos": video_stats,
            "pdfs": pdf_stats,
            "cleanup_opportunities": {
                "stale_processing": stale_videos,
                "failed_videos": video_stats["failed"],
                "unfinished_total": video_stats["unfinished"] + pdf_stats["unfinished"],
            },
            "total_files": video_stats["total"] + pdf_stats["total"],
            "timestamp": timezone.now().isoformat(),
        }

    def _get_video_stats(self) -> dict[str, int]:
        return self._get_media_stats(
            _scoped(self.request, VideoFile).select_related("state")
        )

    def _get_pdf_stats(self) -> dict[str, int]:
        return self._get_media_stats(
            _scoped(self.request, RawPdfFile).select_related("state")
        )

    @staticmethod
    def _get_media_stats(media: Iterable[VideoFile | RawPdfFile]) -> dict[str, int]:
        stats: dict[str, int] = dict.fromkeys(
            (
                "total",
                "not_started",
                "processing",
                "done",
                "failed",
                "validated",
                "unfinished",
            ),
            0,
        )
        for item in media:
            stats["total"] += 1
            state = item.state
            resolved = (
                state.anonymization_status if state else AnonymizationState.NOT_STARTED
            )
            match anonymization_phase(resolved):
                case AnonymizationPhase.NOT_STARTED:
                    stats["not_started"] += 1
                    stats["unfinished"] += 1
                case AnonymizationPhase.IN_PROGRESS:
                    stats["processing"] += 1
                    stats["unfinished"] += 1
                case AnonymizationPhase.FAILED:
                    stats["failed"] += 1
                    stats["unfinished"] += 1
                case AnonymizationPhase.AWAITING_VALIDATION:
                    stats["done"] += 1
                case AnonymizationPhase.VALIDATED:
                    stats["validated"] += 1
        return stats

    def _perform_cleanup(
        self, query: MediaManagementCleanupQueryPayload
    ) -> MediaManagementCleanupResultPayload:
        if query.file_id is not None:
            return self._cleanup_single_media(query, query.file_id)
        if query.cleanup_type == "unfinished":
            return self._cleanup_unfinished_media(query.force)
        if query.cleanup_type == "failed":
            return self._cleanup_failed_media(query.force)
        if query.cleanup_type == "stale":
            return self._cleanup_stale_processing(query.force)

        # Each guarded deletion commits independently of subsequent files.
        unfinished = self._cleanup_unfinished_media(query.force)
        failed = self._cleanup_failed_media(query.force)
        stale = self._cleanup_stale_processing(query.force)
        return MediaManagementCleanupResultPayload(
            cleanup_type=query.cleanup_type,
            force=query.force,
            removed_items=unfinished.removed_items
            + failed.removed_items
            + stale.removed_items,
            summary=MediaManagementSummaryPayload(
                videos_removed=unfinished.summary.videos_removed
                + failed.summary.videos_removed,
                pdfs_removed=unfinished.summary.pdfs_removed
                + failed.summary.pdfs_removed,
                total_removed=unfinished.summary.total_removed
                + failed.summary.total_removed
                + stale.summary.total_removed,
                stale_videos_removed=stale.summary.stale_videos_removed,
                dry_run=not query.force,
            ),
        )

    def _cleanup_single_media(
        self, query: MediaManagementCleanupQueryPayload, file_id: int
    ) -> MediaManagementCleanupResultPayload:
        kind = CaseDocumentMediaType(query.media_type)
        media: VideoFile | RawPdfFile
        match kind:
            case CaseDocumentMediaType.VIDEO:
                media = _scoped(self.request, VideoFile).get(pk=file_id)
                uploaded_at = media.uploaded_at
            case CaseDocumentMediaType.PDF:
                media = _scoped(self.request, RawPdfFile).get(pk=file_id)
                uploaded_at = media.date_created
        item = MediaManagementItemPayload(
            id=file_id,
            type=kind.value,
            status=media.state.anonymization_status.value
            if media.state
            else "no_state",
            uploaded_at=uploaded_at.isoformat(),
        )
        if query.force:
            media.delete()
        return MediaManagementCleanupResultPayload(
            cleanup_type=query.cleanup_type,
            force=query.force,
            removed_items=[item],
            summary=MediaManagementSummaryPayload(
                videos_removed=int(kind is CaseDocumentMediaType.VIDEO),
                pdfs_removed=int(kind is CaseDocumentMediaType.PDF),
                total_removed=1,
                dry_run=not query.force,
            ),
        )

    def _cleanup_unfinished_media(
        self, force: bool
    ) -> MediaManagementCleanupResultPayload:
        removed_items: list[MediaManagementItemPayload] = []
        unfinished_videos = (
            _scoped(self.request, VideoFile).select_related("state").order_by("pk")
        )
        for video in unfinished_videos.iterator():
            if not video.state:
                if force:
                    video_record = cast(_VideoRecord, video)
                    removed_items.append(
                        MediaManagementItemPayload(
                            id=video_record.id,
                            type="video",
                            filename=video_record.original_file_name,
                            status="no_state",
                            uploaded_at=video_record.uploaded_at.isoformat(),
                        )
                    )
                    video_record.delete()
                continue
            video_status = video.state.anonymization_status.value
            is_unfinished = video_status in {
                "not_started",
                "extracting_frames",
                "processing_anonymization",
                "failed",
            }
            if is_unfinished and (force or video_status != "not_started"):
                video_record = cast(_VideoRecord, video)
                removed_items.append(
                    MediaManagementItemPayload(
                        id=video_record.id,
                        type="video",
                        filename=video_record.original_file_name,
                        status=video_status,
                        uploaded_at=video_record.uploaded_at.isoformat(),
                    )
                )
                if force:
                    video_record.delete()
        return MediaManagementCleanupResultPayload(
            cleanup_type="unfinished",
            force=force,
            removed_items=removed_items,
            summary=MediaManagementSummaryPayload(
                videos_removed=len(removed_items),
                pdfs_removed=0,
                total_removed=len(removed_items),
                dry_run=not force,
            ),
        )

    def _cleanup_failed_media(self, force: bool) -> MediaManagementCleanupResultPayload:
        removed_items: list[MediaManagementItemPayload] = []
        failed_videos = (
            _scoped(self.request, VideoFile).select_related("state").order_by("pk")
        )
        for video in failed_videos.iterator():
            if video.state and video.state.anonymization_status.value == "failed":
                video_record = cast(_VideoRecord, video)
                removed_items.append(
                    MediaManagementItemPayload(
                        id=video_record.id,
                        type="video",
                        filename=video_record.original_file_name,
                        status="failed",
                        uploaded_at=video_record.uploaded_at.isoformat(),
                    )
                )
                if force:
                    video_record.delete()
        deleted_count = len(removed_items)
        return MediaManagementCleanupResultPayload(
            cleanup_type="failed",
            force=force,
            removed_items=removed_items,
            summary=MediaManagementSummaryPayload(
                videos_removed=deleted_count,
                pdfs_removed=0,
                total_removed=deleted_count,
                dry_run=not force,
            ),
        )

    def _cleanup_stale_processing(
        self, force: bool
    ) -> MediaManagementCleanupResultPayload:
        stale_threshold = timezone.now() - timedelta(hours=2)
        removed_items: list[MediaManagementItemPayload] = []
        stale_videos = (
            _scoped(self.request, VideoFile)
            .filter(
                uploaded_at__lt=stale_threshold,
                state__frames_extracted=True,
                state__sensitive_meta_processed=False,
            )
            .select_related("state")
            .order_by("pk")
        )
        for video in stale_videos.iterator():
            video_record = cast(_VideoRecord, video)
            video_status = video.state.anonymization_status if video.state else None
            status_value = (
                f"stale_{video_status.value}"
                if video_status is not None
                else "stale_no_state"
            )
            removed_items.append(
                MediaManagementItemPayload(
                    id=video_record.id,
                    type="video",
                    filename=video_record.original_file_name,
                    status=status_value,
                    uploaded_at=video_record.uploaded_at.isoformat(),
                    stale_duration_hours=(
                        timezone.now() - video_record.uploaded_at
                    ).total_seconds()
                    / 3600,
                )
            )
            if force:
                video_record.delete()
        deleted_count = len(removed_items)
        return MediaManagementCleanupResultPayload(
            cleanup_type="stale",
            force=force,
            removed_items=removed_items,
            summary=MediaManagementSummaryPayload(
                videos_removed=0,
                pdfs_removed=0,
                total_removed=deleted_count,
                stale_videos_removed=deleted_count,
                dry_run=not force,
            ),
        )


@api_view(["DELETE"])
@permission_classes([PolicyPermission])
def force_remove_media(
    request: Request, file_id: int, media_type: str | None = None
) -> Response:
    try:
        kind = CaseDocumentMediaType(media_type)
    except ValueError:
        return Response(
            {
                "detail": "An explicit media type (video or pdf) is required in the deletion URL"
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        match kind:
            case CaseDocumentMediaType.VIDEO:
                media = _scoped(request, VideoFile).get(pk=file_id)
                file_type = "video"
            case CaseDocumentMediaType.PDF:
                media = _scoped(request, RawPdfFile).get(pk=file_id)
                file_type = "pdf"
        # Model deletion owns storage cleanup and signals retain upload provenance.
        media.delete()
        payload = MediaManagementForceRemoveResponsePayload(
            detail=f"{file_type} file (ID: {file_id}) removed successfully",
            file_type=file_type,
            file_id=file_id,
        )
        return Response(payload.model_dump(mode="python"))
    except (VideoFile.DoesNotExist, RawPdfFile.DoesNotExist):
        return Response(
            {"detail": "File not found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    except (ValueError, MediaOperationDeferred):
        return Response(
            {"detail": DELETION_BLOCKED_DETAIL},
            status=status.HTTP_409_CONFLICT,
        )
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Error force removing media %s: %s", file_id, exc)
        return Response(
            {"error": "Force removal failed"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(["POST"])
@permission_classes([PolicyPermission])
def reset_processing_status(request: Request, file_id: int) -> Response:
    try:
        try:
            video = _scoped(request, VideoFile).get(id=file_id)
            if video.state is not None:
                state = video.state
                state.mark_processing_not_started()
                state.refresh_from_db()
            payload = MediaManagementResetStatusResponsePayload(
                detail="Video processing status reset",
                file_type="video",
                file_id=file_id,
            ).model_dump(mode="python")
            payload["new_status"] = (
                video.state.anonymization_status.value
                if video.state
                else AnonymizationState.NOT_STARTED.value
            )
            return Response(payload)
        except VideoFile.DoesNotExist:
            pass

        try:
            pdf = _scoped(request, RawPdfFile).get(id=file_id)
            if pdf.state is not None:
                pdf.state.mark_processing_not_started()
                pdf.state.refresh_from_db()
            payload = MediaManagementResetStatusResponsePayload(
                detail="Report processing status reset",
                file_type="pdf",
                file_id=file_id,
            ).model_dump(mode="python")
            payload["new_status"] = (
                pdf.state.anonymization_status.value
                if pdf.state
                else AnonymizationState.NOT_STARTED.value
            )
            return Response(payload)
        except RawPdfFile.DoesNotExist:
            pass

        return Response(
            {"detail": "File not found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Error resetting status for media %s: %s", file_id, exc)
        return Response(
            {"error": "Reset status failed"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
