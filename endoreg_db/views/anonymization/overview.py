# endoreg_db/api/views/anonymization_overview.py

import logging
from collections.abc import Mapping
from typing import Any, Protocol, cast
from uuid import UUID

from django.contrib.auth.models import Group, User
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from lx_dtypes.models.contracts.anonymization_overview import (
    AnonymizationStatusInfoData,
    OverviewUploadJobMonitoringPayload,
    UploadJobCancellationResponsePayload,
)
from rest_framework import status
from rest_framework.decorators import permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from endoreg_db.authz.permissions import PolicyPermission
from endoreg_db.authz.policy import satisfies
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.state.anonymization import (
    AnonymizationState,
    anonymization_phase,
)
from endoreg_db.openapi import OpenApiAPIView as APIView
from endoreg_db.openapi import api_view
from endoreg_db.serializers.misc.file_overview import (
    CrossCenterProcessedOverviewSerializer,
    FileOverviewSerializer,
    overview_upload_job_media_type,
    overview_upload_job_retry_summary,
    overview_upload_job_summary,
    safe_upload_job_original_filename,
)
from endoreg_db.services.centers.access import resolve_allowed_center_ids
from endoreg_db.services.hub.import_monitoring import (
    can_dismiss_upload_job,
    dismissed_upload_job_filter,
    is_retryable_storage_failure,
    schedule_storage_retry,
)
from endoreg_db.services.hub.ingest import hub_mode_enabled
from endoreg_db.services.imports.processing import import_source_hash
from endoreg_db.services.media.recovery.video_actions import (
    visible_hub_reimport_notices,
    visible_raw_reimport_notices,
)
from endoreg_db.services.privacy.workflow import AnonymizationService
from endoreg_db.services.runtime.polling_coordinator import (
    PollingCoordinator,
    ProcessingLockContext,
)
from endoreg_db.utils.operation_log import (
    ACTION_ANONYMIZATION_START,
    ACTION_ANONYMIZATION_START_REQUESTED,
    STATUS_NOT_STARTED,
    STATUS_PROCESSING,
    record_operation,
)
from endoreg_db.views.access_control import (
    assert_center_scope_allowed,
    filter_center_scoped_queryset,
    filter_video_read_queryset,
)

from ...serializers import VoPPatientDataSerializer

logger = logging.getLogger(__name__)
PERMS = [IsAuthenticated, PolicyPermission]

# Attempts still doing or awaiting work stay visible so operators can act on them.
_ACTIVE_UPLOAD_JOB_STATUSES = frozenset(
    {
        UploadJob.Status.PENDING,
        UploadJob.Status.PROCESSING,
        UploadJob.Status.RETRYING,
        UploadJob.Status.CANCEL_REQUESTED,
    }
)
# Finished attempts are history once another row represents the same source.
_FINISHED_UPLOAD_JOB_STATUSES = frozenset(
    {
        UploadJob.Status.ERROR,
        UploadJob.Status.LOST,
        UploadJob.Status.CANCELLED,
    }
)


# ---------- overview ----------------------------------------------------
class _OverviewItem(Protocol):
    sensitive_meta_id: int | None
    center_id: int | None


class _OverviewUploadJobLike(Protocol):
    sensitive_meta_id: int | None
    content_hash: str
    source_center_id: int | None


class _OverviewUploadJobCarrier(Protocol):
    overview_upload_job: UploadJob | None


class _SerializerDataCarrier(Protocol):
    data: dict[str, object]


def _overview_content_hash(item: VideoFile | RawPdfFile) -> str:
    if isinstance(item, VideoFile):
        return getattr(item, "raw_video_hash", "") or ""
    return getattr(item, "pdf_hash", "") or ""


def _overview_media_type(item: VideoFile | RawPdfFile) -> str:
    return "video" if isinstance(item, VideoFile) else "pdf"


def _attach_overview_upload_jobs(
    items: list[VideoFile | RawPdfFile],
) -> None:
    sensitive_meta_ids = {
        cast(_OverviewItem, item).sensitive_meta_id
        for item in items
        if cast(_OverviewItem, item).sensitive_meta_id is not None
    }
    content_hashes = {
        _overview_content_hash(item) for item in items if _overview_content_hash(item)
    }

    if not sensitive_meta_ids and not content_hashes:
        return

    filters = Q()
    if sensitive_meta_ids:
        filters |= Q(sensitive_meta_id__in=sensitive_meta_ids)
    if content_hashes:
        filters |= Q(content_hash__in=content_hashes) | Q(
            processing_stack__source_sha256__in=content_hashes
        )

    upload_jobs = (
        UploadJob.objects.select_related("source_center")
        .filter(filters)
        .exclude(dismissed_upload_job_filter())
        .order_by("-updated_at", "-created_at")
    )

    by_sensitive_meta_id: dict[tuple[int | None, str, int], list[UploadJob]] = {}
    by_content_hash: dict[tuple[int | None, str, str], UploadJob] = {}
    for upload_job in upload_jobs:
        upload_job_like = cast(_OverviewUploadJobLike, upload_job)
        center_id = upload_job_like.source_center_id
        content_hash = import_source_hash(upload_job)
        media_type = overview_upload_job_media_type(upload_job.content_type)
        if upload_job_like.sensitive_meta_id:
            by_sensitive_meta_id.setdefault(
                (center_id, media_type, upload_job_like.sensitive_meta_id), []
            ).append(upload_job)
        if content_hash:
            identity = (center_id, media_type, content_hash)
            attached = by_content_hash.get(identity)
            # Jobs arrive newest first; an active attempt outranks a newer finished one.
            if attached is None or (
                upload_job.status in _ACTIVE_UPLOAD_JOB_STATUSES
                and attached.status not in _ACTIVE_UPLOAD_JOB_STATUSES
            ):
                by_content_hash[identity] = upload_job

    for item in items:
        overview_item = cast(_OverviewItem, item)
        sensitive_meta_id = overview_item.sensitive_meta_id
        content_hash = _overview_content_hash(item)
        media_type = _overview_media_type(item)
        upload_job = by_content_hash.get(
            (overview_item.center_id, media_type, content_hash)
        )
        # Patient/examination metadata alone does not identify a source document.
        # Only legacy media without a digest may use one unambiguous typed job.
        if not content_hash and sensitive_meta_id is not None:
            candidates = by_sensitive_meta_id.get(
                (overview_item.center_id, media_type, sensitive_meta_id), []
            )
            if len(candidates) == 1:
                upload_job = candidates[0]
        carrier = cast(_OverviewUploadJobCarrier, item)
        setattr(carrier, "_overview_upload_job", upload_job)


class AnonymizationOverviewView(APIView):
    """
    GET /api/anonymization/items/overview/
    --------------------------------------
    Returns a flat list (Video + PDF) ordered by newest upload first.
    """

    permission_classes = [PolicyPermission]

    def get(self, request: Request) -> Response:
        allowed_center_ids = resolve_allowed_center_ids(request.user)
        if allowed_center_ids == frozenset() and not hub_mode_enabled():
            raise PermissionDenied(
                "No center membership is assigned. Contact an administrator."
            )
        items = self.get_queryset(request_user=request.user)
        user = cast(User, request.user)
        local_notice_videos = [
            item
            for item in items
            if isinstance(item, VideoFile)
            and (allowed_center_ids is None or item.center_id in allowed_center_ids)
        ]
        notice_video_ids: set[int] = (
            visible_hub_reimport_notices(
                (item.pk for item in local_notice_videos), user
            )
            if request.user.is_authenticated
            else set()
        )
        raw_notices = (
            visible_raw_reimport_notices(local_notice_videos, user)
            if user.is_authenticated
            and satisfies(
                set(Group.objects.filter(user=user).values_list("name", flat=True)),
                "maintenance:write",
                allow_generic=False,
            )
            else {}
        )
        serializer_data = [
            cast(
                dict[str, object],
                cast(
                    Any,
                    CrossCenterProcessedOverviewSerializer(item)
                    if isinstance(item, VideoFile)
                    and allowed_center_ids is not None
                    and item.center_id not in allowed_center_ids
                    else FileOverviewSerializer(
                        cast(Any, item),
                        context={
                            "request": request,
                            "hub_reimport_notice": isinstance(item, VideoFile)
                            and item.pk in notice_video_ids,
                            "raw_reimport_notice": (
                                {"original_filename": raw_notices[item.pk]}
                                if isinstance(item, VideoFile)
                                and item.pk in raw_notices
                                else None
                            ),
                        },
                    ),
                ).data,
            )
            for item in items
        ]
        serializer_data.extend(
            self._unattached_retryable_upload_job_rows(
                items=items,
                allowed_center_ids=allowed_center_ids,
            )
        )
        # One Rust-owned phase per row so clients never keep their own status lists.
        for row in serializer_data:
            row["anonymization_phase"] = anonymization_phase(
                str(row["anonymization_status"])
            ).value
        serializer_data.sort(
            key=lambda item: str(item.get("created_at") or ""),
            reverse=True,
        )
        return Response(
            serializer_data,
            status=status.HTTP_200_OK,
            headers={"Cache-Control": "private, no-store"} if raw_notices else None,
        )

    def _unattached_retryable_upload_job_rows(
        self,
        *,
        items: list[VideoFile | RawPdfFile],
        allowed_center_ids: frozenset[int] | None,
    ) -> list[dict[str, object]]:
        attached_job_ids = {
            upload_job.pk
            for item in items
            if (
                upload_job := cast(
                    UploadJob | None,
                    getattr(item, "_overview_upload_job", None),
                )
            )
            is not None
        }
        retry_jobs = (
            UploadJob.objects.select_related("source_center")
            .filter(
                status__in=(
                    *_ACTIVE_UPLOAD_JOB_STATUSES,
                    *_FINISHED_UPLOAD_JOB_STATUSES,
                )
            )
            .exclude(pk__in=attached_job_ids)
            .exclude(dismissed_upload_job_filter())
            .order_by("-created_at")
        )
        if allowed_center_ids is not None:
            retry_jobs = retry_jobs.filter(source_center_id__in=allowed_center_ids)

        def _job_identity(job: UploadJob) -> tuple[int | None, str, str]:
            return (
                cast(_OverviewUploadJobLike, job).source_center_id,
                overview_upload_job_media_type(job.content_type),
                import_source_hash(job),
            )

        # One source gets one row. A finished attempt only needs its own row while
        # nothing else represents that source; jobs without a digest cannot be matched.
        jobs = list(retry_jobs)
        represented = {
            (item.center_id, _overview_media_type(item), _overview_content_hash(item))
            for item in items
            if _overview_content_hash(item)
        }
        represented.update(
            _job_identity(job)
            for job in jobs
            if job.status in _ACTIVE_UPLOAD_JOB_STATUSES and import_source_hash(job)
        )
        used_ids = {int(item.pk) for item in items}
        rows: list[dict[str, object]] = []
        for upload_job in jobs:
            if (
                upload_job.status in _FINISHED_UPLOAD_JOB_STATUSES
                and import_source_hash(upload_job)
            ):
                identity = _job_identity(upload_job)
                if identity in represented:
                    continue
                represented.add(identity)
            synthetic_id = -(upload_job.id.int % 2_000_000_000 + 1)
            while synthetic_id in used_ids:
                synthetic_id -= 1
            used_ids.add(synthetic_id)
            media_type = overview_upload_job_media_type(upload_job.content_type)
            filename = safe_upload_job_original_filename(cast(Any, upload_job))
            rows.append(
                {
                    "id": synthetic_id,
                    "filename": filename or f"Import {upload_job.pk}",
                    "media_type": media_type,
                    "anonymization_status": (
                        "failed"
                        if upload_job.status
                        in (UploadJob.Status.ERROR, UploadJob.Status.LOST)
                        else "not_started"
                        if upload_job.status == UploadJob.Status.CANCELLED.value
                        else AnonymizationState.PROCESSING_ANONYMIZING
                    ),
                    "annotation_status": "",
                    "ai_prediction_status": None,
                    "created_at": upload_job.created_at,
                    "sensitive_meta_id": None,
                    "file_size": 0,
                    "upload_job": overview_upload_job_retry_summary(upload_job),
                    "hls_materializations": [],
                    "document_type": None,
                    "pseudo_patient_id": None,
                    "pseudo_examination_id": None,
                    "import_only": True,
                    "can_dismiss_import": can_dismiss_upload_job(upload_job),
                }
            )
        return rows

    def get_queryset(
        self,
        *,
        request_user: object | None = None,
    ) -> list[VideoFile | RawPdfFile]:
        """
        Returns a combined queryset of VideoFile and RawPdfFile instances.
        """
        # 1) VideoFile queryset - only fields that exist on VideoFile
        qs_video = (
            VideoFile.objects.select_related("state", "sensitive_meta", "center")
            .prefetch_related("label_video_segments__state", "hls_artifacts")
            .only(
                "id",
                "original_file_name",
                "processed_file",
                "raw_file",
                "uploaded_at",
                "raw_video_hash",
                "state",
                "sensitive_meta",
                "center",
                "center__center_key",
                "center__display_name",
            )
        )
        # 2) RawPdfFile queryset - only fields that exist on RawPdfFile
        qs_pdf = RawPdfFile.objects.select_related(
            "sensitive_meta", "anonym_examination_report__type"
        ).only(
            "id",
            "file",
            "date_created",
            "text",
            "anonymized_text",
            "pdf_hash",
            "sensitive_meta",
            "raw_meta",
            "anonym_examination_report",
            "anonym_examination_report__type",
            "anonym_examination_report__type__name",
            "sensitive_meta__patient_hash",
            "sensitive_meta__examination_hash",
            "sensitive_meta__pseudo_patient",
            "sensitive_meta__pseudo_examination",
        )

        allowed_center_ids = resolve_allowed_center_ids(request_user)
        qs_video = filter_video_read_queryset(
            queryset=qs_video,
            user=request_user,
        )
        if allowed_center_ids == frozenset():
            qs_pdf = qs_pdf.none()
        elif allowed_center_ids is not None:
            qs_pdf = qs_pdf.filter(center_id__in=allowed_center_ids)

        combined = list(qs_video) + list(qs_pdf)
        _attach_overview_upload_jobs(combined)

        def _created_at(item: VideoFile | RawPdfFile):
            if isinstance(item, VideoFile):
                return getattr(item, "uploaded_at", None)
            return getattr(item, "date_created", None)

        combined.sort(
            key=lambda item: (_created_at(item) is not None, _created_at(item)),
            reverse=True,
        )
        return combined


class UploadJobCancelView(APIView):
    """Request interruption without deleting encrypted sources or valid media."""

    permission_classes = [IsAuthenticated, PolicyPermission]

    @transaction.atomic
    def post(self, request: Request, job_id: UUID | str) -> Response:
        from endoreg_db.services.hub.upload_job_cancellation import (
            UploadJobCancellationConflict,
            request_upload_job_cancellation,
        )

        job = UploadJob.objects.select_for_update().filter(pk=job_id).first()
        if job is None:
            return Response(
                {"detail": "Upload job not found."}, status=status.HTTP_404_NOT_FOUND
            )
        centers = resolve_allowed_center_ids(request.user)
        source_center_id = cast(int | None, getattr(job, "source_center_id", None))
        if centers is not None and source_center_id not in centers:
            raise PermissionDenied("Upload job is outside the assigned center scope.")
        if request.data:
            return Response(
                {"detail": "Cancellation does not accept a request payload."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            job = request_upload_job_cancellation(
                job_id=str(job.pk), actor_id=cast(User, request.user).pk
            )
        except UploadJobCancellationConflict as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        payload = UploadJobCancellationResponsePayload(
            upload_job=OverviewUploadJobMonitoringPayload.model_validate(
                overview_upload_job_summary(cast(Any, job)), strict=False
            )
        )
        return Response(
            payload.to_data(),
            status=(
                status.HTTP_202_ACCEPTED
                if job.status == UploadJob.Status.CANCEL_REQUESTED.value
                else status.HTTP_200_OK
            ),
        )


class UploadJobDismissView(APIView):
    """Hide a terminal attempt without deleting its source or audit history."""

    permission_classes = [IsAuthenticated, PolicyPermission]

    @transaction.atomic
    def post(self, request: Request, job_id: UUID | str) -> Response:
        job = (
            UploadJob.objects.select_for_update(of=("self",)).filter(pk=job_id).first()
        )
        if job is None:
            return Response(
                {"detail": "Upload job not found."}, status=status.HTTP_404_NOT_FOUND
            )
        centers = resolve_allowed_center_ids(request.user)
        source_center_id = cast(int | None, getattr(job, "source_center_id", None))
        if centers is not None and source_center_id not in centers:
            raise PermissionDenied("Upload job is outside the assigned center scope.")
        if not can_dismiss_upload_job(job):
            return Response(
                {
                    "detail": "Only inactive failed import attempts can be removed from the overview."
                },
                status=status.HTTP_409_CONFLICT,
            )
        if job.overview_dismissed_at is None or (
            job.last_attempt_at is not None
            and job.last_attempt_at > job.overview_dismissed_at
        ):
            job.overview_dismissed_at = timezone.now()
            job.overview_dismissed_by = cast(User, request.user)
            job.save(update_fields=["overview_dismissed_at", "overview_dismissed_by"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class UploadJobRetryView(APIView):
    """Make a retained, storage-blocked upload job due for import again."""

    permission_classes = [PolicyPermission]

    @transaction.atomic
    def post(self, request: Request, job_id: UUID | str) -> Response:
        upload_job = (
            UploadJob.objects.select_for_update(of=("self",))
            .select_related("source_center")
            .filter(pk=job_id)
            .first()
        )
        if upload_job is None:
            return Response(
                {"detail": "Upload job not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        allowed_center_ids = resolve_allowed_center_ids(request.user)
        source_center_id = cast(
            int | None,
            getattr(upload_job, "source_center_id", None),
        )
        if (
            allowed_center_ids is not None
            and source_center_id not in allowed_center_ids
        ):
            raise PermissionDenied("Upload job is outside the assigned center scope.")

        from pydantic import (
            BaseModel,
            ConfigDict,
            StrictBool,
        )
        from pydantic import (
            ValidationError as PayloadValidationError,
        )

        from endoreg_db.services.imports.checkpoints import checkpoint_retry_media
        from endoreg_db.services.imports.processing import prioritize_checkpoint

        class PriorityRequest(BaseModel):
            model_config = ConfigDict(extra="forbid")
            prioritize: StrictBool

        if request.data:
            try:
                priority_request = PriorityRequest.model_validate(request.data)
            except PayloadValidationError:
                return Response({"detail": "Expected prioritize=true."}, status=400)
            if not priority_request.prioritize or not prioritize_checkpoint(upload_job):
                return Response(
                    {
                        "code": "prioritization_refused",
                        "detail": "This import cannot currently be prioritized.",
                    },
                    status=409,
                )
            return Response(
                {"detail": "Import priority recorded.", "priority": True}, status=202
            )

        if (
            upload_job.status == UploadJob.Status.RETRYING.value
            and upload_job.retryable
        ):
            self._make_retry_due(upload_job)
        elif checkpoint_retry_media(upload_job) is not None:
            from endoreg_db.services.hub.upload_job_state_machine import (
                admit_upload_job_recovery,
            )

            if not admit_upload_job_recovery(
                upload_job,
                "Operator requested recovery from a completed import checkpoint.",
                delay_seconds=1,
            ):
                return self._retry_refusal(exhausted=True)
        elif is_retryable_storage_failure(upload_job):
            if not schedule_storage_retry(
                upload_job,
                technical_detail=upload_job.error_detail,
            ):
                return self._retry_refusal(exhausted=True)
            self._make_retry_due(upload_job)
        else:
            return self._retry_refusal(
                exhausted=upload_job.status == UploadJob.Status.ERROR.value
                and upload_job.retry_count >= upload_job.max_retries
            )

        return Response(
            {
                "detail": "Upload job queued for retry.",
                "upload_job": overview_upload_job_summary(cast(Any, upload_job)),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @staticmethod
    def _make_retry_due(upload_job: UploadJob) -> None:
        """Advance an admitted retry under the row lock held by post()."""
        upload_job.next_retry_at = timezone.now()
        upload_job.save(update_fields=["next_retry_at", "updated_at"])

    @staticmethod
    def _retry_refusal(*, exhausted: bool) -> Response:
        code, detail = (
            ("retry_exhausted", "The retry limit has been exhausted.")
            if exhausted
            else ("retry_unsafe", "This upload job is not safely retryable.")
        )
        return Response(
            {"code": code, "detail": detail}, status=status.HTTP_409_CONFLICT
        )


# ---------- status with polling protection ------------------------------
def _requested_anonymization_kind(request: Request) -> str | None:
    payload = cast(object, request.data)
    if not isinstance(payload, Mapping):
        raise ValidationError({"media_type": "Expected a request object."})
    request_payload = cast(Mapping[str, object], payload)
    hints = [request.query_params.get("kind"), request_payload.get("media_type")]
    kinds: set[str] = set()
    for hint in hints:
        if hint is None:
            continue
        if not isinstance(hint, str) or hint not in ("pdf", "report", "video"):
            raise ValidationError({"media_type": "Expected video, pdf or report."})
        kinds.add("report" if hint == "pdf" else hint)
    if len(kinds) > 1:
        raise ValidationError({"media_type": "Conflicting media identities."})
    return kinds.pop() if kinds else None


def _scoped_anonymization_media(
    request: Request, file_id: int
) -> VideoFile | RawPdfFile:
    kind = _requested_anonymization_kind(request)
    for model, media_kind in ((VideoFile, "video"), (RawPdfFile, "report")):
        if kind is not None and kind != media_kind:
            continue
        media = (
            filter_center_scoped_queryset(
                queryset=model.objects.select_related("sensitive_meta"),
                user=request.user,
            )
            .filter(pk=file_id)
            .first()
        )
        if media is None:
            continue
        if kind is None:
            other = RawPdfFile if media_kind == "video" else VideoFile
            if filter_center_scoped_queryset(
                queryset=other.objects.filter(pk=file_id), user=request.user
            ).exists():
                raise ValidationError(
                    {
                        "media_type": "This identifier is ambiguous; specify video or pdf."
                    }
                )
        return media
    raise Http404


def _scoped_anonymization_status(
    request: Request, file_id: int
) -> AnonymizationStatusInfoData:
    media = _scoped_anonymization_media(request, file_id)
    if media.sensitive_meta is not None and media.sensitive_meta.center_id is not None:
        assert_center_scope_allowed(request=request, obj=media.sensitive_meta)
    kind = "video" if isinstance(media, VideoFile) else "report"
    info = AnonymizationService.get_status(file_id, kind=kind)
    if not info:
        raise Http404
    return cast(AnonymizationStatusInfoData, info)


@api_view(["GET"])
@permission_classes(PERMS)
def anonymization_status(request: Request, file_id: int) -> Response:
    """
    Get anonymization status with polling rate limiting.
    """
    status_info = _scoped_anonymization_status(request, file_id)
    file_type = status_info.get("media_type") or status_info.get("type") or "video"

    # Wende Rate-Limiting auf den echten Typ an (nicht auf einen evtl. falschen request-Parameter)
    if not PollingCoordinator.can_check_status(file_id, file_type):
        return Response(
            {
                "detail": "Status check rate limited. Please wait before checking again.",
                "file_id": file_id,
                "cooldown_active": True,
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    status_val = (
        status_info.get("anonymization_status")
        or status_info.get("status")
        or "not_started"
    )

    return Response(
        {
            "file_id": file_id,
            "file_type": file_type,
            "anonymization_status": status_val,
            "anonymization_phase": anonymization_phase(status_val).value,
            "integrity_status": status_info.get("integrity_status", ""),
            "integrity_error": status_info.get("integrity_error", ""),
            "processing_locked": PollingCoordinator.is_processing_locked(
                file_id, file_type
            ),
        }
    )


# ---------- start with processing lock ----------------------------------
@api_view(["POST"])
@permission_classes(PERMS)
def start_anonymization(request: Request, file_id: int) -> Response:
    """
    Start anonymization with processing lock to prevent duplicates.
    """
    if not transaction.get_autocommit():
        return Response(
            {
                "detail": (
                    "Synchronous anonymization requires autocommit so its start-request "
                    "audit is durable before processing begins."
                )
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    status_info = _scoped_anonymization_status(request, file_id)
    file_type = status_info.get("media_type") or "unknown"
    status_val = (
        status_info.get("anonymization_status")
        or status_info.get("status")
        or "not_started"
    )
    if status_info.get("integrity_status") == "lost" or status_val == "failed":
        return Response(
            {
                "detail": "File is marked failed/lost and cannot be anonymized",
                "file_id": file_id,
                "file_type": file_type,
                "integrity_status": status_info.get("integrity_status", ""),
                "integrity_error": status_info.get("integrity_error", ""),
            },
            status=status.HTTP_409_CONFLICT,
        )
    # Use processing lock context to prevent duplicate processing
    with ProcessingLockContext(file_id, file_type) as lock:
        if not lock.acquired:
            return Response(
                {
                    "detail": "File is already being processed by another request",
                    "file_id": file_id,
                    "file_type": file_type,
                    "processing_locked": True,
                },
                status=status.HTTP_409_CONFLICT,
            )

        # Direct import requires autocommit for independently visible ownership.
        # Audit the request before any irreversible processing can begin.
        record_operation(
            request,
            action=ACTION_ANONYMIZATION_START_REQUESTED,
            resource_type=file_type,
            resource_id=file_id,
            status_before=status_val,
            status_after=status_val,
        )

        # Proceed with starting anonymization
        service = AnonymizationService()
        started_kind = service.start(file_id, kind=file_type)
        if not started_kind:
            return Response(
                {"detail": "Failed to start anonymization"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Re-read status AFTER starting
        try:
            AnonymizationService.get_status(file_id, kind=file_type)
        except Exception:
            logger.exception(
                "Failed to refresh anonymization status for file %s", file_id
            )

        # 🔐 Write operation log
        record_operation(
            request,
            action=ACTION_ANONYMIZATION_START,
            resource_type=started_kind,
            resource_id=file_id,
            status_before=STATUS_NOT_STARTED,
            status_after=STATUS_PROCESSING,
            meta={
                "file_type_from_status": file_type,
            },
        )

        return Response(
            {
                "detail": f"Anonymization started for {started_kind} file",
                "file_id": file_id,
                "file_type": started_kind,
                "processing_locked": True,
            }
        )


# ---------- current with coordination ------------------------------------
@api_view(["GET", "POST", "PUT"])
@permission_classes(PERMS)
def anonymization_current(request: Request, file_id: int) -> Response:
    """Return patient data only for an unambiguous, in-scope review target."""
    media = _scoped_anonymization_media(request, file_id)
    if media.sensitive_meta is not None:
        assert_center_scope_allowed(request=request, obj=media.sensitive_meta)
    serializer = cast(
        _SerializerDataCarrier,
        VoPPatientDataSerializer(media, context={"request": request}),
    )
    return Response(serializer.data)


# ---------- polling coordinator info ------------------------------------
@api_view(["GET"])
@permission_classes(PERMS)
def polling_coordinator_info(request: Request) -> Response:
    """
    GET /api/anonymization/polling-info/
    Get information about polling coordinator status
    """
    try:
        info = PollingCoordinator.get_processing_locks_info()
        return Response(info)
    except Exception as e:
        logger.exception(f"Error getting polling coordinator info: {e}")
        return Response(
            {"error": "Failed to get coordinator info"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ---------- emergency lock management -----------------------------------
@api_view(["DELETE"])
@permission_classes(PERMS)
def clear_processing_locks(request: Request) -> Response:
    """
    DELETE /api/anonymization/clear-locks/
    Emergency endpoint to clear all processing locks
    """
    if resolve_allowed_center_ids(request.user) is not None:
        raise PermissionDenied("Clearing process-wide locks requires global access.")
    try:
        file_type = request.query_params.get("type")
        cleared_count = PollingCoordinator.clear_all_locks(file_type)
        return Response(
            {
                "detail": "Processing locks cleared",
                "cleared_count": cleared_count,
                "file_type_filter": file_type,
            }
        )
    except Exception as e:
        logger.exception(f"Error clearing processing locks: {e}")
        return Response(
            {"error": "Failed to clear locks"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(["GET"])
@permission_classes(PERMS)
def has_raw_video_file(request: Request, file_id: int) -> Response:
    """
    Return whether the video still has a raw video file.
    """
    video = (
        filter_center_scoped_queryset(
            queryset=VideoFile.objects.all(), user=request.user
        )
        .filter(pk=file_id)
        .first()
    )
    if video is None:
        raise Http404
    return Response({"file_id": file_id, "has_raw": video.has_raw})
