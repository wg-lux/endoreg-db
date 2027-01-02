# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import random
from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any, cast

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from lx_dtypes.models.contracts.json_types import JsonValue
from lx_dtypes.models.contracts.patient_examination_report import (
    PatientExaminationReportMakeReportData,
    PatientExaminationReportMakeReportPayload,
    PatientExaminationReportSubmissionData,
    PatientExaminationReportSubmissionPayload,
    PreferredReportFramePayload,
    ReportExportFrameDetailData,
    ReportFrameCandidatesQuery,
    ReportFrameCandidatesResponse,
    ReportJsonObject,
    ReportPersistedArtifactsData,
    ReportPersistedArtifactsPayload,
    ReportSegmentFrameSelectionData,
    ReportSegmentFrameSelectionPayload,
    ReportSegmentSelectionMap,
    SegmentFramePreviewData,
    SegmentFrameSelectorItemData,
    SegmentFrameSelectorPatchPayload,
    SegmentFrameSelectorQueryPayload,
    SegmentFrameSelectorResponseData,
    dump_make_report_payload,
    dump_persisted_artifacts_payload,
    dump_report_submission_payload,
    dump_segment_frame_selection_payload,
    dump_selector_patch_payload,
    report_json_safe,
    report_json_safe_dict,
    validate_segment_selection_map,
)
from lx_dtypes.terminology.terminology_service import TerminologyError
from ninja import Query as NinjaQuery
from ninja import Router
from ninja.errors import HttpError
from ninja.renderers import JSONRenderer
from pydantic import ValidationError
from rest_framework.exceptions import ValidationError as ReportContextValidationError

from endoreg_db.helpers.model_ids import model_pk, optional_model_pk
from endoreg_db.models.label.label_video_segment.label_video_segment import (
    LabelVideoSegment,
)
from endoreg_db.models.media.frame.frame import Frame
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.medical.patient.patient_finding import PatientFinding
from endoreg_db.models.report.patient_examination_report import PatientExaminationReport
from endoreg_db.schemas.report_persistence import ReportAutoSelectionPayload
from endoreg_db.serializers.report.patient_examination_report import (
    PatientExaminationReportMakeReportResponseSchema,
    PatientExaminationReportSchema,
    PatientExaminationReportSubmissionResponseSchema,
    ReportExportFrameDetailDisplayData,
    SegmentAttachedFindingDisplayData,
    SegmentFrameSelectorItemDisplayData,
    SegmentFrameSelectorResponseSchema,
)
from endoreg_db.services.clinical_lifecycle.persistence import (
    WorkflowConcurrencyError,
    WorkflowStateDriftError,
    journal_report_annotation_changes,
)
from endoreg_db.services.clinical_lifecycle.state_machine import (
    ClinicalLifecycleInvariantError,
    ClinicalLifecycleTransitionError,
)
from endoreg_db.services.reports.frame_export import materialized_report_frame
from endoreg_db.services.reports.frame_selection import (
    SEGMENT_FRAME_SELECTIONS_KEY,
    assign_segment_patient_finding,
    auto_select_report_frames,
    patient_examination_segment_filter,
    persist_segment_selection,
    report_finding_names_de,
    report_frame_candidates,
    segment_patient_findings,
    selected_segment_patient_finding,
)
from endoreg_db.services.reports.history import get_patient_examination_history_context
from endoreg_db.services.reports.persistence import (
    ReportKnowledgeBaseRegistryUnavailableError,
    ReportPersistenceValidationError,
    delete_report_draft,
    eligible_report_documents,
    persist_report_pdf_artifact,
    save_report_submission,
)
from endoreg_db.services.reports.runtime_validation import (
    ReportRuntimeValidationError,
    validate_final_report_submission,
)
from endoreg_db.services.runtime.status_writers import (
    set_patient_examination_report_status,
)
from endoreg_db.utils.media_urls import (
    build_absolute_media_url,
    build_patient_timeline_path,
    build_pdf_stream_path,
    build_video_frame_decoded_stream_path,
)
from endoreg_db.utils.ninja_openapi import json_body_openapi

router = Router(tags=["patient-examination-reports"])

# The renderer the Endoreg Ninja API uses (Ninja's default). Since
# django-ninja 1.6 a Router is a template that can be mounted on several APIs,
# so a handler cannot reach "its" API through ``router.api`` any more.
_RESPONSE_RENDERER = JSONRenderer()
_RESPONSE_CONTENT_TYPE = (
    f"{_RESPONSE_RENDERER.media_type}; charset={_RESPONSE_RENDERER.charset}"
)


def _documented_response(
    request: HttpRequest, status: int, data: Mapping[str, object]
) -> HttpResponse:
    """Render ``data`` with the API renderer, bypassing response-model validation.

    The declared response schema documents the contract. Validating it here
    would run ``PatientExaminationReportSchema`` ORM resolvers on serialized
    dicts and re-encode timestamps, which would change the response bytes.
    """
    content = _RESPONSE_RENDERER.render(request, data, response_status=status)
    return HttpResponse(content, status=status, content_type=_RESPONSE_CONTENT_TYPE)


def _ninja_query(*args: Any, **kwargs: Any) -> Any:
    return cast(Any, NinjaQuery)(*args, **kwargs)


def _authenticated_user_from_request(request: object) -> User | None:
    user = cast(object | None, getattr(request, "user", None))
    if user is not None and bool(getattr(user, "is_authenticated", False)):
        return cast(User, user)
    return None


def _patient_examination_pk(patient_examination: PatientExamination) -> int:
    return model_pk(patient_examination)


def _segment_pk(segment: LabelVideoSegment) -> int:
    return model_pk(segment)


def _segment_video_id(segment: LabelVideoSegment) -> int:
    return int(cast(Any, segment).video_file_id)


def _segment_label_id(segment: LabelVideoSegment) -> int | None:
    label_id = getattr(segment, "label_id", None)
    return int(label_id) if isinstance(label_id, int) else None


def _segment_label_name(segment: LabelVideoSegment) -> str | None:
    label = cast(object | None, getattr(segment, "label", None))
    name = getattr(label, "name", None) if label is not None else None
    return str(name) if name is not None else None


def _segment_label_name_de(segment: LabelVideoSegment) -> str | None:
    """Catalogue German label name; None when absent, never the identifier."""
    label = cast(object | None, getattr(segment, "label", None))
    name_de = getattr(label, "name_de", None) if label is not None else None
    return name_de if isinstance(name_de, str) and name_de.strip() else None


def _segment_start(segment: LabelVideoSegment) -> int:
    return int(cast(Any, segment).start_frame_number)


def _segment_end(segment: LabelVideoSegment) -> int:
    return int(cast(Any, segment).end_frame_number)


def _segment_duration(segment: LabelVideoSegment) -> float | None:
    duration = getattr(segment, "segment_duration", None)
    return float(duration) if isinstance(duration, (int, float)) else None


def _frame_pk(frame: Frame) -> int:
    return model_pk(frame)


def _frame_number(frame: Frame) -> int:
    return int(cast(Any, frame).frame_number)


def _frame_timestamp(frame: Frame) -> float | None:
    timestamp = getattr(frame, "timestamp", None)
    return float(timestamp) if isinstance(timestamp, (int, float)) else None


def _frame_relative_path(frame: Frame) -> str:
    return str(cast(object, getattr(frame, "relative_path", "")))


def _patient_finding_pk(patient_finding: PatientFinding) -> int:
    return model_pk(patient_finding)


def _patient_finding_finding_id(patient_finding: PatientFinding) -> int | None:
    finding_id = getattr(patient_finding, "finding_id", None)
    return int(finding_id) if isinstance(finding_id, int) else None


def _patient_finding_finding_name(patient_finding: PatientFinding) -> str | None:
    finding = cast(object | None, getattr(patient_finding, "finding", None))
    name = getattr(finding, "name", None) if finding is not None else None
    return str(name) if name is not None else None


def _attached_finding_data(
    patient_finding: PatientFinding,
    finding_names_de: Mapping[str, str],
) -> SegmentAttachedFindingDisplayData:
    finding_name = _patient_finding_finding_name(patient_finding)
    return {
        "patient_finding_id": _patient_finding_pk(patient_finding),
        "finding_id": _patient_finding_finding_id(patient_finding),
        "finding_name": finding_name,
        "finding_name_de": (
            finding_names_de.get(finding_name) if finding_name is not None else None
        ),
    }


def _resolve_report_finding_names_de(
    report: PatientExaminationReport,
    finding_names: list[str],
) -> dict[str, str]:
    """Fail closed when the pinned terminology of the report cannot be loaded."""
    try:
        return report_finding_names_de(report, finding_names)
    except TerminologyError as exc:
        # A missing registry is a deployment failure, as in report persistence.
        unavailable = exc.status >= 500 or isinstance(exc.__cause__, OSError)
        raise HttpError(
            503 if unavailable else 409,
            "Die Terminologie des Berichts ist nicht verfügbar; deutsche "
            "Befundnamen können nicht aufgelöst werden. / The report terminology "
            f"is unavailable; German finding names cannot be resolved ({exc}).",
        ) from exc
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc


def _report_pk(report: PatientExaminationReport) -> int:
    return model_pk(report)


def _report_status(report: PatientExaminationReport) -> str:
    return str(cast(object, getattr(report, "status", "")))


def _report_template_name(report: PatientExaminationReport) -> str:
    return str(cast(object, getattr(report, "template_name", "")))


def _report_rendered_text(report: PatientExaminationReport) -> str:
    return str(cast(object, getattr(report, "rendered_text", "")))


def _report_patient_examination(
    report: PatientExaminationReport,
) -> PatientExamination:
    return cast(PatientExamination, getattr(report, "patient_examination"))


def _serialized_report_data(report: PatientExaminationReport) -> ReportJsonObject:
    # Ninja/Pydantic replacement for DRF serializer.data
    return report_json_safe_dict(
        PatientExaminationReportSchema.model_validate(report).model_dump(mode="json")
    )


def _request_json_object(request: HttpRequest) -> ReportJsonObject:
    try:
        decoded: object = json.loads(request.body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise HttpError(400, "Request body must be UTF-8 encoded JSON.") from exc
    except json.JSONDecodeError as exc:
        raise HttpError(400, "Request body must be a valid JSON object.") from exc

    if isinstance(decoded, Mapping):
        decoded_mapping = cast(Mapping[object, object], decoded)
        mapped: dict[str, object] = {
            str(key): value for key, value in decoded_mapping.items()
        }
        if set(mapped) == {"payload"}:
            decoded = mapped["payload"]
    if not isinstance(decoded, Mapping):
        raise HttpError(400, "Request body must be a valid JSON object.")
    return report_json_safe_dict(cast(Mapping[str, JsonValue], decoded))


class PatientExaminationReportApi:
    SEGMENT_FRAME_SELECTIONS_KEY = SEGMENT_FRAME_SELECTIONS_KEY

    def __init__(self, request: HttpRequest) -> None:
        self.request = request

    def _is_privileged_user(self, user: object | None) -> bool:
        return bool(
            user
            and getattr(user, "is_authenticated", False)
            and (
                getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)
            )
        )

    def _allowed_center_ids_for_user(self, user: object | None) -> set[int] | None:
        from endoreg_db.services.centers.access import resolve_allowed_center_ids

        allowed_center_ids = resolve_allowed_center_ids(user)
        return None if allowed_center_ids is None else set(allowed_center_ids)

    def _apply_center_scope(
        self, queryset: QuerySet[PatientExaminationReport]
    ) -> QuerySet[PatientExaminationReport]:
        allowed_center_ids = self._allowed_center_ids_for_user(
            getattr(self.request, "user", None)
        )
        if allowed_center_ids is None:
            return queryset
        if not allowed_center_ids:
            return queryset.none()
        return queryset.filter(
            patient_examination__patient__center_id__in=allowed_center_ids
        )

    def _get_scoped_patient_examination(
        self,
        patient_examination_id: int,
    ) -> PatientExamination:
        queryset = PatientExamination.objects.select_related("patient", "examination")
        allowed_center_ids = self._allowed_center_ids_for_user(
            getattr(self.request, "user", None)
        )
        if allowed_center_ids is not None:
            queryset = queryset.filter(patient__center_id__in=allowed_center_ids)
        patient_examination = queryset.filter(pk=patient_examination_id).first()
        if patient_examination is None:
            raise HttpError(
                403,
                "You do not have access to this patient examination or it does not exist.",
            )
        return patient_examination

    def get_queryset(
        self,
        *,
        patient_examination_id: int | None = None,
        patient_id: int | None = None,
        status: str | None = None,
        template_name: str | None = None,
        is_active: bool | None = None,
        broad_list: bool = False,
    ) -> QuerySet[PatientExaminationReport]:
        queryset = self._apply_center_scope(
            PatientExaminationReport.objects.all()
            .select_related(
                "patient_examination",
                "created_by",
                "updated_by",
                "finalized_by",
            )
            .prefetch_related("source_documents")
        )

        if patient_examination_id is not None:
            queryset = queryset.filter(patient_examination_id=patient_examination_id)
        elif (
            patient_id is None
            and broad_list
            and not self._is_privileged_user(getattr(self.request, "user", None))
        ):
            queryset = queryset.none()

        if patient_id is not None:
            queryset = queryset.filter(patient_examination__patient_id=patient_id)

        if status is not None:
            queryset = queryset.filter(status=status)
        if template_name is not None:
            queryset = queryset.filter(template_name=template_name)
        if is_active is not None:
            queryset = queryset.filter(is_active=is_active)

        return queryset.order_by("-updated_at", "-id")

    @staticmethod
    def _prediction_segment_query() -> Q:
        return Q(prediction_meta__isnull=False) | Q(source__name="prediction")

    def _build_persisted_artifacts_payload(
        self,
        *,
        patient_examination: PatientExamination,
        persisted_report_artifact_id: int | None,
        persisted_pdf_artifact_id: int | None,
    ) -> ReportPersistedArtifactsData | None:
        if not persisted_pdf_artifact_id and not persisted_report_artifact_id:
            return None

        patient_id = getattr(patient_examination, "patient_id", None)
        pdf_id = persisted_pdf_artifact_id

        payload = ReportPersistedArtifactsPayload(
            full_report_id=persisted_report_artifact_id,
            pdf_id=persisted_pdf_artifact_id,
            pdf_view_url=(
                build_absolute_media_url(
                    self.request,
                    build_pdf_stream_path(pdf_id, file_type="processed"),
                )
                if pdf_id is not None
                else None
            ),
            pdf_download_url=(
                build_absolute_media_url(
                    self.request,
                    build_pdf_stream_path(
                        pdf_id,
                        file_type="raw",
                        download=True,
                    ),
                )
                if pdf_id is not None
                else None
            ),
            patient_timeline_url=(
                build_absolute_media_url(
                    self.request,
                    build_patient_timeline_path(int(patient_id)),
                )
                if isinstance(patient_id, int)
                else None
            ),
        )
        return dump_persisted_artifacts_payload(payload)

    def _patient_examination_segments(
        self,
        patient_examination: PatientExamination,
    ) -> QuerySet[LabelVideoSegment]:
        segments = (
            LabelVideoSegment.objects.select_related("video_file", "label", "source")
            .prefetch_related("patient_findings__finding")
            .filter(
                self._patient_examination_segment_filter(patient_examination),
                state__is_validated=True,
                video_file__state__anonymized=True,
                video_file__state__anonymization_validated=True,
                video_file__state__processing_error=False,
            )
            .distinct()
            .order_by("video_file_id", "start_frame_number", "id")
        )
        center_ids = self._allowed_center_ids_for_user(
            getattr(self.request, "user", None)
        )
        if center_ids is not None:
            segments = segments.filter(video_file__center_id__in=center_ids)
        return segments

    def _patient_examination_segment_filter(
        self,
        patient_examination: PatientExamination,
    ) -> Q:
        return patient_examination_segment_filter(patient_examination)

    def _resolve_report_for_export(
        self,
        *,
        patient_examination: PatientExamination,
        report_id: int | None,
    ) -> PatientExaminationReport | None:
        queryset = self._apply_center_scope(
            PatientExaminationReport.objects.select_related(
                "patient_examination__patient"
            )
        ).filter(patient_examination=patient_examination)

        if report_id is not None:
            return queryset.filter(pk=report_id).first()

        return queryset.filter(is_active=True).order_by("-updated_at", "-id").first()

    @staticmethod
    def _segment_midpoint_frame(segment: LabelVideoSegment) -> int:
        return int((_segment_start(segment) + _segment_end(segment)) // 2)

    @staticmethod
    def _get_segment_selection_map(
        report: PatientExaminationReport,
    ) -> ReportSegmentSelectionMap:
        payload = report_json_safe_dict(getattr(report, "editor_payload", {}))
        selections = payload.get(
            PatientExaminationReportApi.SEGMENT_FRAME_SELECTIONS_KEY,
            {},
        )
        return validate_segment_selection_map(selections)

    def _persist_segment_selection(
        self,
        *,
        report: PatientExaminationReport,
        segment_id: int,
        selection_value: ReportSegmentFrameSelectionData | None,
    ) -> None:
        persist_segment_selection(
            report,
            segment_id=segment_id,
            selection=selection_value,
            user=_authenticated_user_from_request(self.request),
        )

    def _selected_frame_for_export(
        self,
        *,
        segment: LabelVideoSegment,
        selection: ReportSegmentFrameSelectionData,
    ) -> Frame | None:
        stored_frame_number = selection.get("frame_number")
        if stored_frame_number is not None:
            try:
                selected_frame_number = int(stored_frame_number)
            except (TypeError, ValueError):
                selected_frame_number = None
        else:
            selected_frame_number = None

        frame_qs = (
            segment.get_frames().filter(timestamp__gte=0).order_by("frame_number")
        )

        if selected_frame_number is not None:
            selected = frame_qs.filter(frame_number=selected_frame_number).first()
            if selected is not None:
                return selected
            raise HttpError(409, "The selected report frame no longer exists.")

        midpoint = self._segment_midpoint_frame(segment)
        return frame_qs.filter(frame_number__gte=midpoint).first() or frame_qs.first()

    @staticmethod
    def _frame_caption(
        *,
        segment: LabelVideoSegment,
        frame: Frame,
        patient_finding: PatientFinding | None,
        finding_name_de: str | None = None,
    ) -> str:
        parts = [
            _segment_label_name_de(segment)
            or _segment_label_name(segment)
            or "KI-Vorhersage",
            f"Bild {_frame_number(frame)}",
        ]

        timestamp = _frame_timestamp(frame)
        if timestamp is not None:
            parts.append(f"{timestamp:.1f}s")

        finding_name = (
            _patient_finding_finding_name(patient_finding)
            if patient_finding is not None
            else None
        )
        # The PDF caption shows the German name of the pinned terminology; the
        # identifier remains only where that terminology has no such finding.
        caption_finding = finding_name_de or finding_name
        if caption_finding:
            parts.append(caption_finding)

        return " | ".join(part for part in parts if part)

    def _collect_report_export_frames(
        self,
        *,
        patient_examination: PatientExamination,
        report: PatientExaminationReport,
        max_frames: int,
        frame_scope: ExitStack,
        preferred_frame: PreferredReportFramePayload | None = None,
        selected_frames: list[PreferredReportFramePayload] | None = None,
    ) -> tuple[list[str], list[str], list[ReportExportFrameDetailData], list[str]]:
        explicit_frames = (
            selected_frames
            if selected_frames is not None
            else ([preferred_frame] if preferred_frame is not None else None)
        )
        if explicit_frames is not None:
            if len(explicit_frames) > max_frames:
                raise HttpError(422, "Selected frames exceed the export limit.")
            paths: list[str] = []
            captions: list[str] = []
            details: list[ReportExportFrameDetailData] = []
            for preferred_frame in explicit_frames:
                frame = (
                    Frame.objects.select_related("video__state")
                    .filter(
                        video_id=preferred_frame.video_id,
                        video__examination_id=patient_examination.pk,
                        frame_number=preferred_frame.frame_number,
                    )
                    .first()
                )
                if frame is None:
                    raise HttpError(
                        404,
                        "Selected report frame is not available for this examination.",
                    )
                if frame.timestamp != preferred_frame.timestamp:
                    raise HttpError(
                        409,
                        "Selected report frame timestamp changed; reload the preview.",
                    )
                path = frame_scope.enter_context(materialized_report_frame(frame))
                caption = f"Bild {frame.frame_number} | {frame.timestamp}s"
                detail: ReportExportFrameDetailDisplayData = {
                    "segment_id": None,
                    "video_id": preferred_frame.video_id,
                    "frame_id": _frame_pk(frame),
                    "frame_number": frame.frame_number,
                    "timestamp": preferred_frame.timestamp,
                    "label_name": None,
                    "label_name_de": None,
                    "finding_name": None,
                    "finding_name_de": None,
                    "caption": caption,
                    "stream_url": build_absolute_media_url(
                        self.request,
                        build_video_frame_decoded_stream_path(
                            preferred_frame.video_id,
                            frame.frame_number,
                            file_type="processed",
                        ),
                    ),
                }
                paths.append(str(path))
                captions.append(caption)
                details.append(detail)
            return paths, captions, details, []
        selection_map = self._get_segment_selection_map(report)

        selected_segment_ids: list[int] = []
        for key in selection_map:
            try:
                selected_segment_ids.append(int(key))
            except (TypeError, ValueError):
                continue

        segments = self._patient_examination_segments(patient_examination)
        if selected_segment_ids:
            segments = segments.filter(pk__in=selected_segment_ids)
        else:
            prediction_segments = segments.filter(self._prediction_segment_query())
            segments = prediction_segments if prediction_segments.exists() else segments

        frame_paths: list[str] = []
        captions: list[str] = []
        details: list[ReportExportFrameDetailData] = []
        warnings: list[str] = []
        export_segments = list(segments[:max_frames])
        finding_names_de = _resolve_report_finding_names_de(
            report,
            [
                name
                for segment in export_segments
                for finding in segment_patient_findings(segment, patient_examination)
                if (name := _patient_finding_finding_name(finding)) is not None
            ],
        )

        for segment in export_segments:
            segment_id = _segment_pk(segment)
            selection = selection_map.get(str(segment_id), {})

            frame = self._selected_frame_for_export(
                segment=segment,
                selection=selection,
            )
            if frame is None:
                warnings.append(f"No frame identity found for segment {segment_id}.")
                continue

            frame_path = frame_scope.enter_context(materialized_report_frame(frame))

            try:
                patient_finding = selected_segment_patient_finding(
                    segment,
                    patient_examination,
                    patient_finding_id=selection.get("patient_finding_id"),
                )
            except ValueError as exc:
                raise HttpError(409, str(exc)) from exc

            finding_name = (
                _patient_finding_finding_name(patient_finding)
                if patient_finding is not None
                else None
            )
            finding_name_de = (
                finding_names_de.get(finding_name) if finding_name is not None else None
            )
            caption = self._frame_caption(
                segment=segment,
                frame=frame,
                patient_finding=patient_finding,
                finding_name_de=finding_name_de,
            )

            video_id = _segment_video_id(segment)
            frame_number = _frame_number(frame)

            frame_paths.append(str(frame_path))
            captions.append(caption)
            detail: ReportExportFrameDetailDisplayData = {
                "segment_id": segment_id,
                "video_id": video_id,
                "frame_id": _frame_pk(frame),
                "frame_number": frame_number,
                "label_name": _segment_label_name(segment),
                "label_name_de": _segment_label_name_de(segment),
                "finding_name": finding_name,
                "finding_name_de": finding_name_de,
                "stream_url": build_absolute_media_url(
                    self.request,
                    build_video_frame_decoded_stream_path(
                        video_id, frame_number, file_type="processed"
                    ),
                ),
                "caption": caption,
            }
            details.append(detail)

        return frame_paths, captions, details, warnings

    @staticmethod
    def _build_report_export_blocks(
        *,
        report: PatientExaminationReport,
        frame_details: list[ReportExportFrameDetailData],
    ) -> list[dict[str, Any]]:
        rendered_text = _report_rendered_text(report)
        blocks: list[dict[str, Any]] = [
            {
                "type": "paragraph",
                "text": rendered_text or "Kein Berichtstext vorhanden.",
            }
        ]

        if frame_details:
            blocks.append(
                {
                    "type": "sentence_group",
                    "section_title": "Bilder aus der KI-Vorhersage",
                    "variables": {},
                    "sentences": [
                        {
                            "template": str(detail["caption"]),
                            "enabled": True,
                        }
                        for detail in frame_details
                    ],
                }
            )

        return blocks

    def _get_or_create_selection_report(
        self,
        *,
        patient_examination: PatientExamination,
        report_id: int | None,
        template_name: str | None = None,
    ) -> tuple[PatientExaminationReport, bool]:
        user = _authenticated_user_from_request(self.request)
        if report_id is not None:
            report = (
                self._apply_center_scope(
                    PatientExaminationReport.objects.select_related(
                        "patient_examination__patient"
                    )
                )
                .filter(pk=report_id, patient_examination=patient_examination)
                .first()
            )
            if report is None:
                raise HttpError(403, "Report not found for this patient examination.")
            if report.updated_by_id is not None and report.updated_by != user:
                raise HttpError(
                    403, "Select your own examination report for frame annotation."
                )
            return report, False

        existing = (
            self._apply_center_scope(
                PatientExaminationReport.objects.select_related(
                    "patient_examination__patient"
                )
            )
            .filter(
                patient_examination=patient_examination, is_active=True, updated_by=user
            )
            .order_by("-updated_at", "-id")
            .first()
        )
        if existing is not None:
            return existing, False

        report = PatientExaminationReport.objects.create(
            patient_examination=patient_examination,
            template_name=template_name or "segment_frame_selection",
            title="Segment Frame Selection",
            status=PatientExaminationReport.Status.DRAFT,
            editor_payload={self.SEGMENT_FRAME_SELECTIONS_KEY: {}},
            created_by=user,
            updated_by=user,
        )
        return report, True

    def _resolve_segment_frame_number(
        self,
        *,
        segment: LabelVideoSegment,
        request_data: Mapping[str, Any],
        current_frame_number: int | None,
    ) -> tuple[int | None, str]:
        action = str(request_data.get("action", "set")).lower()

        if action == "clear":
            return None, "cleared"

        start_n = _segment_start(segment)
        end_n = _segment_end(segment)

        if action == "random":
            frame_numbers = list(
                segment.get_frames()
                .order_by("frame_number")
                .values_list("frame_number", flat=True)
            )
            if frame_numbers:
                return int(random.choice(frame_numbers)), "random"
            return random.randint(start_n, end_n), "random_segment_range"

        if action == "step":
            raw_step = request_data.get("step", 5)
            try:
                step = int(raw_step)
            except (TypeError, ValueError):
                step = 5

            base = (
                current_frame_number
                if current_frame_number is not None
                else self._segment_midpoint_frame(segment)
            )
            return max(start_n, min(end_n, base + step)), f"step_{step}"

        if "frame_number" not in request_data:
            return (
                (
                    current_frame_number
                    if current_frame_number is not None
                    else self._segment_midpoint_frame(segment)
                ),
                "default",
            )

        try:
            frame_number_raw = request_data.get("frame_number")
            if frame_number_raw is None:
                raise ValueError
            chosen = int(frame_number_raw)
        except (TypeError, ValueError):
            raise HttpError(400, "frame_number must be an integer")

        return max(start_n, min(end_n, chosen)), "set"

    def _resolve_patient_finding_for_segment(
        self,
        *,
        patient_examination: PatientExamination,
        segment: LabelVideoSegment,
        finding_id: int | None,
        patient_finding_id: int | None,
    ) -> PatientFinding | None:
        try:
            return assign_segment_patient_finding(
                segment,
                patient_examination,
                finding_id=finding_id,
                patient_finding_id=patient_finding_id,
                user=_authenticated_user_from_request(self.request),
            )
        except ValueError as exc:
            raise HttpError(409, str(exc)) from exc

    def _serialize_segment_frame_item(
        self,
        *,
        patient_examination: PatientExamination,
        segment: LabelVideoSegment,
        selection_map: ReportSegmentSelectionMap,
        finding_names_de: Mapping[str, str],
    ) -> SegmentFrameSelectorItemDisplayData:
        segment_id = _segment_pk(segment)
        selection = selection_map.get(str(segment_id), {})

        stored_frame_number = selection.get("frame_number")
        if isinstance(stored_frame_number, str) and stored_frame_number.isdigit():
            stored_frame_number = int(stored_frame_number)
        if not isinstance(stored_frame_number, int):
            stored_frame_number = None

        attached_findings = segment_patient_findings(segment, patient_examination)
        patient_finding = None
        if (
            selection.get("patient_finding_id") is not None
            or len(attached_findings) <= 1
        ):
            try:
                patient_finding = selected_segment_patient_finding(
                    segment,
                    patient_examination,
                    patient_finding_id=selection.get("patient_finding_id"),
                )
            except ValueError as exc:
                raise HttpError(409, str(exc)) from exc

        frame_qs = (
            segment.get_frames().filter(timestamp__gte=0).order_by("frame_number")
        )
        available_frame_numbers = [
            int(frame_number)
            for frame_number in frame_qs.values_list("frame_number", flat=True)
        ]

        midpoint = self._segment_midpoint_frame(segment)
        selected_frame_number = stored_frame_number
        if selected_frame_number is None and available_frame_numbers:
            selected_frame_number = min(
                available_frame_numbers,
                key=lambda number: (abs(number - midpoint), number),
            )

        selected_frame = frame_qs.filter(frame_number=selected_frame_number).first()

        frame_preview: SegmentFramePreviewData | None = None
        if selected_frame is not None:
            selected_frame_number_value = _frame_number(selected_frame)
            frame_stream_path = build_video_frame_decoded_stream_path(
                _segment_video_id(segment),
                selected_frame_number_value,
                file_type="processed",
            )
            frame_preview = {
                "frame_id": _frame_pk(selected_frame),
                "frame_number": selected_frame_number_value,
                "timestamp": _frame_timestamp(selected_frame),
                "relative_path": str(getattr(selected_frame, "relative_path", "")),
                "file_exists": bool(getattr(selected_frame, "is_extracted", False)),
                "stream_url": self.request.build_absolute_uri(frame_stream_path),
            }

        controls_frame = (
            selected_frame_number if selected_frame_number is not None else midpoint
        )
        random_candidate = (
            int(random.choice(available_frame_numbers))
            if available_frame_numbers
            else random.randint(_segment_start(segment), _segment_end(segment))
        )

        return {
            "segment_id": segment_id,
            "video_id": _segment_video_id(segment),
            "label_id": _segment_label_id(segment),
            "label_name": _segment_label_name(segment),
            "label_name_de": _segment_label_name_de(segment),
            "start_frame_number": _segment_start(segment),
            "end_frame_number": _segment_end(segment),
            "segment_duration_seconds": _segment_duration(segment),
            "selected_frame_number": selected_frame_number,
            "selected_frame": frame_preview,
            "controls": {
                "random_frame_number": random_candidate,
                "step_backward_5_frame_number": max(
                    _segment_start(segment),
                    controls_frame - 5,
                ),
                "step_forward_5_frame_number": min(
                    _segment_end(segment),
                    controls_frame + 5,
                ),
            },
            "attached_finding": (
                _attached_finding_data(patient_finding, finding_names_de)
                if patient_finding is not None
                else None
            ),
            "attached_findings": [
                _attached_finding_data(finding, finding_names_de)
                for finding in attached_findings
            ],
            "selection_meta": {
                "updated_at": selection.get("updated_at"),
                "selection_source": (
                    selection.get("selection_source", "stored") if selection else None
                ),
            },
        }

    def build_segment_frame_selector_response(
        self,
        *,
        patient_examination: PatientExamination,
        report: PatientExaminationReport,
        auto_created: bool,
    ) -> SegmentFrameSelectorResponseData:
        try:
            selection_map = self._get_segment_selection_map(report)
        except ValueError as exc:
            raise HttpError(409, str(exc)) from exc

        segments = list(self._patient_examination_segments(patient_examination))
        finding_names_de = _resolve_report_finding_names_de(
            report,
            [
                name
                for segment in segments
                for finding in segment_patient_findings(segment, patient_examination)
                if (name := _patient_finding_finding_name(finding)) is not None
            ],
        )

        items: list[SegmentFrameSelectorItemData] = [
            self._serialize_segment_frame_item(
                patient_examination=patient_examination,
                segment=segment,
                selection_map=selection_map,
                finding_names_de=finding_names_de,
            )
            for segment in segments
        ]

        return {
            "patient_examination_id": _patient_examination_pk(patient_examination),
            "report_id": _report_pk(report),
            "report_status": _report_status(report),
            "report_template_name": _report_template_name(report),
            "auto_created_report": auto_created,
            "storage_key": self.SEGMENT_FRAME_SELECTIONS_KEY,
            "count": len(items),
            "results": items,
        }


@router.get(
    "/",
    response=list[PatientExaminationReportSchema],
)
def list_reports(
    request: HttpRequest,
    patient_examination_id: int | None = _ninja_query(default=None),
    patient_id: int | None = _ninja_query(default=None),
    status: str | None = _ninja_query(default=None),
    template_name: str | None = _ninja_query(default=None),
    is_active: bool | None = _ninja_query(default=None),
    only_mine: bool = False,
) -> QuerySet[PatientExaminationReport]:
    api = PatientExaminationReportApi(request)
    reports = api.get_queryset(
        patient_examination_id=patient_examination_id,
        patient_id=patient_id,
        status=status,
        template_name=template_name,
        is_active=is_active,
        broad_list=True,
    )
    if only_mine:
        user = _authenticated_user_from_request(request)
        return reports.filter(updated_by=user) if user is not None else reports.none()
    return reports


@router.get("/source-documents", response=list[int])
def source_documents(request: HttpRequest, patient_examination_id: int) -> list[int]:
    examination = PatientExaminationReportApi(request)._get_scoped_patient_examination(
        patient_examination_id
    )
    return list(eligible_report_documents(examination).values_list("pk", flat=True))


_SOURCE_WORKFLOW_CONFLICTS = (
    WorkflowStateDriftError,
    WorkflowConcurrencyError,
    ClinicalLifecycleInvariantError,
    ClinicalLifecycleTransitionError,
)


@router.post(
    "/save-submission",
    response={
        200: PatientExaminationReportSubmissionResponseSchema,
        201: PatientExaminationReportSubmissionResponseSchema,
        400: dict[str, str],
        409: dict[str, str],
        422: dict[str, str],
        503: dict[str, str],
    },
    openapi_extra=json_body_openapi(PatientExaminationReportSubmissionPayload),
)
def save_submission(
    request: HttpRequest,
) -> HttpResponse:
    api = PatientExaminationReportApi(request)
    try:
        payload = PatientExaminationReportSubmissionPayload.model_validate(
            _request_json_object(request)
        )
    except ValidationError as exc:
        raise HttpError(422, exc.json(include_input=False)) from exc
    data: PatientExaminationReportSubmissionData = dump_report_submission_payload(
        payload
    )

    api._get_scoped_patient_examination(data["patient_examination_id"])

    try:
        result = save_report_submission(
            patient_examination_id=data["patient_examination_id"],
            template_name=data["template_name"],
            knowledge_base_module=data.get("knowledge_base_module", ""),
            knowledge_base_version=data.get("knowledge_base_version", ""),
            editor_payload=data.get("editor_payload"),
            rendered_text=data.get("rendered_text", ""),
            status=data.get("status", PatientExaminationReport.Status.DRAFT),
            user=_authenticated_user_from_request(request),
            report_id=data.get("report_id"),
            expected_version=data.get("expected_version"),
            patient_data=data.get("patient_data"),
            patient_interventions=data.get("patient_interventions"),
            indications=payload.indications
            if "indications" in payload.model_fields_set
            else None,
            findings=payload.findings
            if "findings" in payload.model_fields_set
            else None,
            source_document_ids=data.get("source_document_ids"),
            title=data.get("title", ""),
            template_version=data.get("template_version", ""),
            template_hash=data.get("template_hash", ""),
            history_limit=data.get("history_limit", 5),
        )
    except _SOURCE_WORKFLOW_CONFLICTS as exc:
        raise HttpError(
            409, "Source document workflow conflict. Reload before retrying."
        ) from exc
    except ReportRuntimeValidationError as exc:
        raise HttpError(422, json.dumps(exc.result)) from exc
    except ReportPersistenceValidationError as exc:
        raise HttpError(422, json.dumps(exc.detail)) from exc
    except ReportContextValidationError as exc:
        raise HttpError(422, json.dumps(exc.detail)) from exc
    except ReportKnowledgeBaseRegistryUnavailableError as exc:
        raise HttpError(
            503,
            "The configured knowledge-base registry is unavailable.",
        ) from exc

    persisted_artifacts = api._build_persisted_artifacts_payload(
        patient_examination=_report_patient_examination(result.report),
        persisted_report_artifact_id=result.persisted_report_artifact_id,
        persisted_pdf_artifact_id=result.persisted_pdf_artifact_id,
    )

    persisted_dtypes_record = (
        report_json_safe_dict(
            cast(Mapping[str, JsonValue], result.persisted_dtypes_record)
        )
        if result.persisted_dtypes_record is not None
        else None
    )
    persisted_dtypes_record_updated_at = (
        report_json_safe(result.persisted_dtypes_record_updated_at)
        if result.persisted_dtypes_record_updated_at is not None
        else None
    )

    response_data: dict[str, Any] = {
        "report": _serialized_report_data(result.report),
        "created": result.created,
        "warnings": result.warnings,
        "history_context": result.history_context,
        "persisted_dtypes_record": persisted_dtypes_record,
        "persisted_dtypes_record_updated_at": persisted_dtypes_record_updated_at,
        "persisted_report_artifact_id": result.persisted_report_artifact_id,
        "persisted_pdf_artifact_id": result.persisted_pdf_artifact_id,
        "persisted_artifacts": persisted_artifacts,
    }

    return _documented_response(request, 201 if result.created else 200, response_data)


@router.post(
    "/make-report",
    response={
        200: PatientExaminationReportMakeReportResponseSchema,
        400: dict[str, str],
        404: dict[str, str],
        409: dict[str, str],
        422: dict[str, str],
        500: dict[str, str],
    },
    openapi_extra=json_body_openapi(PatientExaminationReportMakeReportPayload),
)
def make_report(
    request: HttpRequest,
) -> tuple[int, dict[str, str]] | HttpResponse:
    api = PatientExaminationReportApi(request)
    try:
        payload = PatientExaminationReportMakeReportPayload.model_validate(
            _request_json_object(request)
        )
    except ValidationError as exc:
        raise HttpError(422, json.dumps(exc.errors())) from exc
    data: PatientExaminationReportMakeReportData = dump_make_report_payload(payload)

    patient_examination = api._get_scoped_patient_examination(
        data["patient_examination_id"]
    )
    report = api._resolve_report_for_export(
        patient_examination=patient_examination,
        report_id=data.get("report_id"),
    )
    if report is None:
        return 404, {"detail": "No report found for this patient examination."}
    try:
        with transaction.atomic(), ExitStack() as frame_scope:
            patient_examination = PatientExamination.objects.select_for_update().get(
                pk=patient_examination.pk
            )
            locked_report = (
                PatientExaminationReport.objects.select_for_update()
                .filter(pk=report.pk, patient_examination=patient_examination)
                .first()
            )
            if (
                locked_report is None
                or locked_report.version != report.version
                or locked_report.is_active != report.is_active
            ):
                raise HttpError(
                    409, "Report changed before generation; reload and retry."
                )
            report = locked_report
            submitted_identity = (
                data["knowledge_base_module"],
                data["knowledge_base_version"],
            )
            examination_identity = (
                patient_examination.knowledge_base_module,
                patient_examination.knowledge_base_version,
            )
            report_identity = (
                report.knowledge_base_module,
                report.knowledge_base_version,
            )
            if (
                submitted_identity != examination_identity
                or submitted_identity != report_identity
            ):
                raise HttpError(
                    409,
                    "The submitted knowledge-base identity does not match the persisted "
                    "PatientExamination and report identity.",
                )

            runtime_validation = validate_final_report_submission(
                patient_examination,
                template_name=_report_template_name(report),
            )
            user = _authenticated_user_from_request(request)

            frame_paths, frame_captions, frame_details, frame_warnings = (
                api._collect_report_export_frames(
                    patient_examination=patient_examination,
                    report=report,
                    max_frames=data["max_frames"],
                    frame_scope=frame_scope,
                    preferred_frame=payload.preferred_frame,
                    selected_frames=payload.selected_frames,
                )
            )
            section_blocks = api._build_report_export_blocks(
                report=report, frame_details=frame_details
            )
            with journal_report_annotation_changes(
                list(report.source_documents.values_list("pk", flat=True)), user
            ):
                report.runtime_validation_snapshot = runtime_validation
                if set_patient_examination_report_status(
                    report, PatientExaminationReport.Status.FINAL.value
                ):
                    report.version += 1
                    report.finalized_at = timezone.now()
                    report.finalized_by = user
                    report.save(
                        update_fields=[
                            "status",
                            "version",
                            "finalized_at",
                            "finalized_by",
                            "updated_at",
                            "runtime_validation_snapshot",
                        ]
                    )
                else:
                    report.save(
                        update_fields=["runtime_validation_snapshot", "updated_at"]
                    )

            (
                persisted_report_artifact_id,
                persisted_pdf_artifact_id,
            ) = persist_report_pdf_artifact(
                report,
                patient_examination,
                rendered_text=_report_rendered_text(report),
                section_blocks=section_blocks,
                frame_image_paths=frame_paths,
                frame_captions=frame_captions,
                patient_identity=dict(data["patient"]),
                strict_renderer=True,
            )
    except _SOURCE_WORKFLOW_CONFLICTS as exc:
        raise HttpError(
            409, "Source document workflow conflict. Reload before retrying."
        ) from exc
    except ReportRuntimeValidationError as exc:
        raise HttpError(422, json.dumps(exc.result)) from exc
    except HttpError:
        raise
    except Exception as exc:
        return 500, {"detail": f"PDF report generation failed ({type(exc).__name__})."}

    persisted_artifacts = api._build_persisted_artifacts_payload(
        patient_examination=patient_examination,
        persisted_report_artifact_id=persisted_report_artifact_id,
        persisted_pdf_artifact_id=persisted_pdf_artifact_id,
    )

    return _documented_response(
        request,
        200,
        {
            "report": _serialized_report_data(report),
            "warnings": frame_warnings,
            "included_frame_count": len(frame_details),
            "included_frames": frame_details,
            "persisted_report_artifact_id": persisted_report_artifact_id,
            "persisted_pdf_artifact_id": persisted_pdf_artifact_id,
            "persisted_artifacts": persisted_artifacts,
        },
    )


@router.get("/frame-candidates", response=ReportFrameCandidatesResponse)
def get_report_frame_candidates(
    request: HttpRequest,
    query: ReportFrameCandidatesQuery = _ninja_query(...),
) -> ReportFrameCandidatesResponse:
    api = PatientExaminationReportApi(request)
    examination = api._get_scoped_patient_examination(query.patient_examination_id)
    return report_frame_candidates(model_pk(examination), query)


@router.get(
    "/segment-frame-selector",
    response=SegmentFrameSelectorResponseSchema,
)
def get_segment_frame_selector(
    request: HttpRequest,
) -> SegmentFrameSelectorResponseData:
    api = PatientExaminationReportApi(request)
    try:
        selector_query = SegmentFrameSelectorQueryPayload.model_validate(
            {
                "patient_examination_id": request.GET.get("patient_examination_id"),
                "report_id": request.GET.get("report_id"),
            }
        )
    except ValidationError as exc:
        raise HttpError(422, json.dumps(exc.errors())) from exc

    patient_examination = api._get_scoped_patient_examination(
        selector_query.patient_examination_id
    )
    report, auto_created = api._get_or_create_selection_report(
        patient_examination=patient_examination,
        report_id=selector_query.report_id,
    )

    return api.build_segment_frame_selector_response(
        patient_examination=patient_examination,
        report=report,
        auto_created=auto_created,
    )


@router.patch(
    "/segment-frame-selector",
    response=SegmentFrameSelectorResponseSchema,
)
@transaction.atomic
def patch_segment_frame_selector(
    request: HttpRequest,
) -> SegmentFrameSelectorResponseData:
    api = PatientExaminationReportApi(request)
    try:
        selector_patch = SegmentFrameSelectorPatchPayload.model_validate(
            _request_json_object(request)
        )
    except ValidationError as exc:
        raise HttpError(422, json.dumps(exc.errors())) from exc
    data = dump_selector_patch_payload(selector_patch)

    patient_examination = api._get_scoped_patient_examination(
        selector_patch.patient_examination_id
    )
    PatientExamination.objects.select_for_update().get(pk=patient_examination.pk)

    report, auto_created = api._get_or_create_selection_report(
        patient_examination=patient_examination,
        report_id=selector_patch.report_id,
        template_name=selector_patch.template_name,
    )

    segment = (
        api._patient_examination_segments(patient_examination)
        .filter(pk=selector_patch.segment_id)
        .first()
    )
    if segment is None:
        raise HttpError(404, "Segment not found for this patient examination.")

    try:
        selection_map = api._get_segment_selection_map(report)
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc

    current = selection_map.get(str(_segment_pk(segment)), {})
    current_frame_number = (
        current.get("frame_number")
        if isinstance(current.get("frame_number"), int)
        else None
    )

    frame_number, selection_source = api._resolve_segment_frame_number(
        segment=segment,
        request_data=data,
        current_frame_number=current_frame_number,
    )
    if selector_patch.patient_finding_id is not None and not (
        frame_number is not None
        and segment.get_frames()
        .filter(frame_number=frame_number, timestamp__gte=0)
        .exists()
    ):
        raise HttpError(
            409, "Select an available processed frame within the reviewed segment."
        )

    selected_finding_id = selector_patch.patient_finding_id
    if selected_finding_id is None and selector_patch.finding_id is None:
        selected_finding_id = current.get("patient_finding_id")
    patient_finding = api._resolve_patient_finding_for_segment(
        patient_examination=patient_examination,
        segment=segment,
        finding_id=selector_patch.finding_id,
        patient_finding_id=selected_finding_id,
    )

    segment_pk = _segment_pk(segment)
    video_id = _segment_video_id(segment)

    if frame_number is None:
        api._persist_segment_selection(
            report=report,
            segment_id=segment_pk,
            selection_value=None,
        )
    else:
        selected_frame = Frame.objects.filter(
            video_id=video_id,
            frame_number=frame_number,
        ).first()

        selection_payload = ReportSegmentFrameSelectionPayload(
            segment_id=segment_pk,
            video_id=video_id,
            frame_number=int(frame_number),
            frame_id=optional_model_pk(selected_frame),
            relative_path=(
                _frame_relative_path(selected_frame)
                if selected_frame is not None
                else None
            ),
            finding_id=(
                _patient_finding_finding_id(patient_finding)
                if patient_finding is not None
                else None
            ),
            patient_finding_id=(
                _patient_finding_pk(patient_finding)
                if patient_finding is not None
                else None
            ),
            updated_at=timezone.now().isoformat(),
            selection_source=selection_source,
        )

        api._persist_segment_selection(
            report=report,
            segment_id=segment_pk,
            selection_value=dump_segment_frame_selection_payload(selection_payload),
        )

    report.refresh_from_db()

    return api.build_segment_frame_selector_response(
        patient_examination=patient_examination,
        report=report,
        auto_created=auto_created,
    )


@router.post(
    "/segment-frame-selector",
    response=SegmentFrameSelectorResponseSchema,
)
def post_segment_frame_selector(
    request: HttpRequest,
) -> SegmentFrameSelectorResponseData:
    api = PatientExaminationReportApi(request)
    try:
        command = ReportAutoSelectionPayload.model_validate(
            _request_json_object(request)
        )
    except ValidationError as exc:
        raise HttpError(422, json.dumps(exc.errors())) from exc
    patient_examination = api._get_scoped_patient_examination(
        command.patient_examination_id
    )
    report, auto_created = api._get_or_create_selection_report(
        patient_examination=patient_examination,
        report_id=command.report_id,
        template_name=command.template_name,
    )
    try:
        auto_select_report_frames(
            report,
            command=command,
            segments=api._patient_examination_segments(patient_examination),
            user=_authenticated_user_from_request(request),
        )
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc

    report.refresh_from_db()

    return api.build_segment_frame_selector_response(
        patient_examination=patient_examination,
        report=report,
        auto_created=auto_created,
    )


@router.get(
    "/history-context",
    response=dict[str, Any],
)
def history_context(
    request: HttpRequest,
    patient_examination_id: int = _ninja_query(...),
    limit: int = _ninja_query(default=5, ge=1, le=50),
) -> dict[str, Any]:
    api = PatientExaminationReportApi(request)
    patient_examination = api._get_scoped_patient_examination(patient_examination_id)

    return cast(
        dict[str, Any],
        get_patient_examination_history_context(
            patient_examination,
            limit=max(1, min(limit, 50)),
        ),
    )


@router.delete("/{report_id}", response={204: None})
def delete_draft(
    request: HttpRequest,
    report_id: int,
    expected_version: int = _ninja_query(..., ge=1),
) -> tuple[int, None]:
    api = PatientExaminationReportApi(request)
    report = api.get_queryset().filter(pk=report_id).first()
    if report is None:
        raise HttpError(404, "Report not found.")
    try:
        delete_report_draft(
            patient_examination_id=_patient_examination_pk(report.patient_examination),
            report_id=report_id,
            expected_version=expected_version,
            user=_authenticated_user_from_request(request),
        )
    except ReportPersistenceValidationError as exc:
        raise HttpError(409, json.dumps(exc.detail)) from exc
    return 204, None


@router.get(
    "/{report_id}",
    response=PatientExaminationReportSchema,
)
def get_report(
    request: HttpRequest,
    report_id: int,
) -> PatientExaminationReport:
    api = PatientExaminationReportApi(request)
    report = api.get_queryset().filter(pk=report_id).first()
    if report is None:
        raise HttpError(404, "Report not found.")
    return report
