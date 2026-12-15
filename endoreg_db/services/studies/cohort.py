from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, NotRequired, TypedDict, cast

from django.db.models import (
    Exists,
    F,
    Func,
    JSONField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils.dateparse import parse_date
from lx_dtypes.models.contracts.application_settings import AnnotationProfession
from lx_dtypes.models.contracts.patient_examination_report import (
    PatientFindingHistoryData,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.label.annotation.image_classification import (
    ImageClassificationAnnotation,
)
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.medical.finding.finding import Finding
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.medical.patient.patient_finding import PatientFinding
from endoreg_db.models.other.study_vocabulary_clinical import (
    StudyVocabularyClinicalChange,
)
from endoreg_db.services.reports.history import get_patient_finding_summaries
from endoreg_db.services.studies.collections import with_study_record
from endoreg_db.utils.media_urls import (
    build_absolute_media_url,
    build_pdf_stream_path,
    build_video_hls_playlist_path,
)

MAX_COHORT_PREVIEW_ROWS = 500
DEFAULT_COHORT_PREVIEW_ROWS = 100


class StudyMediaRow(TypedDict):
    id: int
    patient_examination_id: int
    stream_url: str
    availability: str


class StudyReportRow(StudyMediaRow):
    document_type: str


class StudyExaminationRow(TypedDict):
    study_finding_names: NotRequired[list[str]]
    patient_examination_id: int
    examination_name: str
    examination_date: str | None
    findings: list[PatientFindingHistoryData]


class StudyCaseRow(TypedDict):
    patient_examination_id: int
    patient_examination_ids: list[int]
    patient_id: int
    examination_name: str
    examination_date: str | None
    examinations: list[StudyExaminationRow]
    center_keys: list[str]
    findings: list[str]
    annotation_labels: list[str]
    reports: list[StudyReportRow]
    videos: list[StudyMediaRow]


class StudySummary(TypedDict):
    case_count: int
    patient_count: int
    report_count: int
    video_count: int


class StudyCenterOption(TypedDict):
    key: str
    label: str


class StudyOptions(TypedDict):
    centers: list[StudyCenterOption]
    examinations: list[str]
    document_types: list[str]
    findings: list[str]
    annotation_labels: list[str]


class StudyFiltersPayload(TypedDict):
    date_from: str | None
    date_to: str | None
    center_key: str
    examination_name: str
    document_type: str
    finding: str
    annotation_label: str
    has_report: bool | None
    has_video: bool | None
    limit: int


class StudyCohortPayload(TypedDict):
    schema_version: str
    filters: StudyFiltersPayload
    summary: StudySummary
    cases: list[StudyCaseRow]
    options: StudyOptions


@dataclass(frozen=True)
class StudyCohortFilters:
    date_from: date | None = None
    date_to: date | None = None
    center_key: str = ""
    examination_name: str = ""
    document_type: str = ""
    finding: str = ""
    annotation_label: str = ""
    has_report: bool | None = None
    has_video: bool | None = None
    limit: int = DEFAULT_COHORT_PREVIEW_ROWS
    preferred_report_profession: AnnotationProfession | None = None


@dataclass(slots=True)
class _CohortScope:
    filtered_cases: QuerySet[PatientExamination]
    reports: QuerySet[RawPdfFile]
    videos: QuerySet[VideoFile]
    summary: StudySummary
    preview_cases: list[PatientExamination]


@dataclass(slots=True)
class _PreviewMedia:
    reports_by_case: dict[int, list[StudyReportRow]]
    videos_by_case: dict[int, list[StudyMediaRow]]
    center_options: dict[str, StudyCenterOption]
    center_keys_by_case: dict[int, set[str]]
    document_types: set[str]
    video_ids: list[int]


@dataclass(slots=True)
class _ScopeOptions:
    examinations: list[object]
    findings: Sequence[object]
    annotation_labels: list[object]


def _query_text(query_params: Mapping[str, Any], key: str) -> str:
    return str(query_params.get(key, "") or "").strip()


def _parse_optional_date(query_params: Mapping[str, Any], key: str) -> date | None:
    raw_value = _query_text(query_params, key)
    if not raw_value:
        return None
    parsed = parse_date(raw_value)
    if parsed is None:
        raise ValueError(f"{key} must use YYYY-MM-DD format.")
    return parsed


def _query_boolean_text(query_params: Mapping[str, Any], key: str) -> str:
    value = query_params.get(key)
    return str(value) if isinstance(value, bool) else _query_text(query_params, key)


def parse_study_cohort_filters(
    query_params: Mapping[str, Any],
    *,
    preferred_report_profession: AnnotationProfession | None = None,
) -> StudyCohortFilters:
    date_from = _parse_optional_date(query_params, "date_from")
    date_to = _parse_optional_date(query_params, "date_to")
    has_report, has_video, limit = native.validate_study_cohort_filters(
        (
            date_from.toordinal() if date_from is not None else None,
            date_to.toordinal() if date_to is not None else None,
        ),
        _query_boolean_text(query_params, "has_report"),
        _query_boolean_text(query_params, "has_video"),
        _query_text(query_params, "limit"),
        DEFAULT_COHORT_PREVIEW_ROWS,
        MAX_COHORT_PREVIEW_ROWS,
    )

    return StudyCohortFilters(
        preferred_report_profession=preferred_report_profession,
        date_from=date_from,
        date_to=date_to,
        center_key=_query_text(query_params, "center_key"),
        examination_name=_query_text(query_params, "examination_name"),
        document_type=_query_text(query_params, "document_type"),
        finding=_query_text(query_params, "finding"),
        annotation_label=_query_text(query_params, "annotation_label"),
        has_report=has_report,
        has_video=has_video,
        limit=limit,
    )


def _eligible_report_queryset(cohort_id: int | None = None) -> QuerySet[RawPdfFile]:
    reports = (
        RawPdfFile.objects.select_related(
            "center",
            "state",
            "pdf_type",
            "anonym_examination_report__type",
        )
        .filter(
            state__anonymization_validated=True,
            state__processed_file_sha256__gt="",
        )
        .exclude(processed_file="")
    )
    if cohort_id is None:
        return reports
    changes = (
        StudyVocabularyClinicalChange.objects.filter(
            Q(kind="pdf", object_id=OuterRef("pk"))
            | Q(kind="report", object_id=OuterRef("anonym_examination_report_id")),
            cohort_id=cohort_id,
            resolution__dataset_mode="per_study",
        )
        .order_by("-pk")
        .annotate(choice=Coalesce("target", Value("")))
    )
    # An empty choice means mandatory re-edit. Only absent projections may
    # fall through to the underlying metadata.
    return reports.annotate(study_document_type=Subquery(changes.values("choice")[:1]))


def _eligible_video_queryset() -> QuerySet[VideoFile]:
    return (
        VideoFile.objects.select_related("center", "state")
        .filter(
            state__anonymization_validated=True,
            state__processed_file_sha256__gt="",
        )
        .exclude(processed_file="")
    )


def _report_case_filter(case_ids: QuerySet[PatientExamination]) -> Q:
    case_id_subquery = cast(Any, Subquery(case_ids.values("pk")))
    return Q(examination_id__in=case_id_subquery) | Q(
        anonym_examination_report__patient_examination_id__in=case_id_subquery
    )


def _video_case_filter(case_ids: QuerySet[PatientExamination]) -> Q:
    case_id_subquery = cast(Any, Subquery(case_ids.values("pk")))
    return Q(examination_id__in=case_id_subquery)


def _base_case_queryset(
    *, include_without_media: bool = False
) -> QuerySet[PatientExamination]:
    eligible_reports = _eligible_report_queryset().filter(
        Q(examination_id=OuterRef("pk"))
        | Q(anonym_examination_report__patient_examination_id=OuterRef("pk"))
    )
    eligible_videos = _eligible_video_queryset().filter(
        Q(examination_id=OuterRef("pk"))
    )
    queryset = (
        PatientExamination.objects.select_related(
            "patient", "patient__center", "examination"
        )
        .filter(
            patient__is_real_person=False,
            patient__patient_hash__isnull=False,
        )
        .exclude(patient__patient_hash="")
        .annotate(
            cohort_has_report=Exists(eligible_reports),
            cohort_has_video=Exists(eligible_videos),
        )
    )
    if not include_without_media:
        queryset = queryset.filter(Q(cohort_has_report=True) | Q(cohort_has_video=True))
    return queryset


def _apply_filters(
    queryset: QuerySet[PatientExamination],
    filters: StudyCohortFilters,
    *,
    include_without_media: bool = False,
    cohort_id: int | None = None,
) -> QuerySet[PatientExamination]:
    if filters.date_from is not None:
        queryset = queryset.filter(date_start__gte=filters.date_from)
    if filters.date_to is not None:
        queryset = queryset.filter(date_start__lte=filters.date_to)
    if filters.examination_name:
        queryset = queryset.filter(examination__name__iexact=filters.examination_name)
    if filters.finding and filters.preferred_report_profession is not None:
        queryset = with_study_record(queryset, filters.preferred_report_profession)
        findings = Q(pk__in=[])
        for name in Finding.objects.filter(name__iexact=filters.finding).values_list(
            "name", flat=True
        ):
            findings |= Q(
                study_source_record__contains={"patient_findings": [{"finding": name}]}
            )
        queryset = queryset.filter(findings)
    elif filters.finding:
        queryset = queryset.filter(
            patient_findings__is_active=True,
            patient_findings__finding__name__iexact=filters.finding,
        )
    if filters.has_report is not None:
        queryset = queryset.filter(Q(cohort_has_report=filters.has_report))
    if filters.has_video is not None:
        queryset = queryset.filter(Q(cohort_has_video=filters.has_video))

    if filters.center_key:
        matching_report = _eligible_report_queryset().filter(
            Q(examination_id=OuterRef("pk"))
            | Q(anonym_examination_report__patient_examination_id=OuterRef("pk")),
            center__center_key=filters.center_key,
        )
        matching_video = _eligible_video_queryset().filter(
            Q(examination_id=OuterRef("pk")),
            center__center_key=filters.center_key,
        )
        center_match = Q(cohort_center_report=True) | Q(cohort_center_video=True)
        if include_without_media:
            center_match |= Q(patient__center__center_key=filters.center_key)
        queryset = queryset.annotate(
            cohort_center_report=Exists(matching_report),
            cohort_center_video=Exists(matching_video),
        ).filter(center_match)

    if filters.document_type:
        match_type = (
            Q(pdf_type__name__iexact=filters.document_type)
            | Q(anonym_examination_report__type__name__iexact=filters.document_type)
            | Q(raw_meta__document_type__iexact=filters.document_type)
        )
        if cohort_id is not None:
            match_type = Q(study_document_type__iexact=filters.document_type) | (
                Q(study_document_type__isnull=True) & match_type
            )
        matching_report = _eligible_report_queryset(cohort_id).filter(
            Q(examination_id=OuterRef("pk"))
            | Q(anonym_examination_report__patient_examination_id=OuterRef("pk")),
            match_type,
        )
        queryset = queryset.annotate(
            cohort_document_type=Exists(matching_report)
        ).filter(cohort_document_type=True)

    if filters.annotation_label:
        matching_annotation = (
            ImageClassificationAnnotation.objects.filter(
                value=True,
                label__name__iexact=filters.annotation_label,
                frame__video__state__anonymization_validated=True,
                frame__video__state__processed_file_sha256__gt="",
            )
            .exclude(frame__video__processed_file="")
            .filter(Q(frame__video__examination_id=OuterRef("pk")))
        )
        queryset = queryset.annotate(
            cohort_annotation_label=Exists(matching_annotation)
        ).filter(cohort_annotation_label=True)

    return queryset.distinct()


def _field_file_available(field_file: object | None) -> bool:
    name = str(getattr(field_file, "name", "") or "").strip()
    storage = getattr(field_file, "storage", None)
    if not name or storage is None:
        return False
    try:
        if not bool(storage.exists(name)):
            return False
        size = getattr(field_file, "size", 0)
        return int(size or 0) > 0
    except (OSError, ValueError, TypeError):
        return False


def _report_case_id(report: RawPdfFile) -> int | None:
    if report.examination_id is not None:
        return report.examination_id
    full_report = report.anonym_examination_report
    if full_report is None:
        return None
    return full_report.patient_examination_id


def _video_case_id(video: VideoFile) -> int | None:
    return video.examination_id


def _report_document_type(report: RawPdfFile) -> str:
    projected = getattr(report, "study_document_type", None)
    if isinstance(projected, str):
        return projected
    full_report = report.anonym_examination_report
    full_report_type = getattr(full_report, "type", None)
    full_report_type_name = str(getattr(full_report_type, "name", "") or "").strip()
    if full_report_type_name:
        return full_report_type_name

    pdf_type_name = str(getattr(report.pdf_type, "name", "") or "").strip()
    if pdf_type_name:
        return pdf_type_name

    raw_meta = report.raw_meta
    if isinstance(raw_meta, dict):
        raw_value = raw_meta.get("document_type")
        if isinstance(raw_value, str):
            return raw_value.strip()
    return ""


def _center_option(center: object | None) -> StudyCenterOption | None:
    if center is None:
        return None
    key = str(getattr(center, "center_key", "") or "").strip()
    if not key:
        return None
    label = str(
        getattr(center, "display_name", "") or getattr(center, "name", "") or key
    ).strip()
    return {"key": key, "label": label}


def _serialize_filters(filters: StudyCohortFilters) -> StudyFiltersPayload:
    return {
        "date_from": filters.date_from.isoformat() if filters.date_from else None,
        "date_to": filters.date_to.isoformat() if filters.date_to else None,
        "center_key": filters.center_key,
        "examination_name": filters.examination_name,
        "document_type": filters.document_type,
        "finding": filters.finding,
        "annotation_label": filters.annotation_label,
        "has_report": filters.has_report,
        "has_video": filters.has_video,
        "limit": filters.limit,
    }


def query_study_cohort_examinations(
    filters: StudyCohortFilters,
    *,
    case_scope: QuerySet[PatientExamination] | None = None,
    include_without_media: bool = False,
    cohort_id: int | None = None,
) -> QuerySet[PatientExamination]:
    """Apply canonical cohort filters without the presentation-only preview limit."""
    candidates = _base_case_queryset(include_without_media=include_without_media)
    if case_scope is not None:
        candidates = candidates.filter(pk__in=case_scope.values("pk"))
    return _apply_filters(
        candidates,
        filters,
        include_without_media=include_without_media,
        cohort_id=cohort_id,
    )


def _build_cohort_scope(
    filters: StudyCohortFilters,
    *,
    case_scope: QuerySet[PatientExamination] | None = None,
    include_without_media: bool = False,
    cohort_id: int | None = None,
) -> _CohortScope:
    filtered_cases = query_study_cohort_examinations(
        filters,
        case_scope=case_scope,
        include_without_media=include_without_media,
        cohort_id=cohort_id,
    )
    patient_count = filtered_cases.values("patient__patient_hash").distinct().count()
    reports = _eligible_report_queryset(cohort_id).filter(
        _report_case_filter(filtered_cases)
    )
    videos = _eligible_video_queryset().filter(_video_case_filter(filtered_cases))
    report_count = reports.order_by().values("pk").distinct().count()
    video_count = videos.order_by().values("pk").distinct().count()
    preview_patient_hashes = list(
        filtered_cases.values("patient__patient_hash")
        .annotate(
            latest_examination_date=Max("date_start"),
            latest_patient_examination_id=Max("pk"),
        )
        .order_by(
            F("latest_examination_date").desc(nulls_last=True),
            "-latest_patient_examination_id",
        )
        .values_list("patient__patient_hash", flat=True)[: filters.limit]
    )
    preview_cases = list(
        filtered_cases.filter(
            patient__patient_hash__in=preview_patient_hashes
        ).order_by(F("date_start").desc(nulls_last=True), "-pk")
    )
    return _CohortScope(
        filtered_cases=filtered_cases,
        reports=reports,
        videos=videos,
        summary={
            "case_count": patient_count,
            "patient_count": patient_count,
            "report_count": report_count,
            "video_count": video_count,
        },
        preview_cases=preview_cases,
    )


def _empty_preview_media() -> _PreviewMedia:
    return _PreviewMedia(
        reports_by_case={},
        videos_by_case={},
        center_options={},
        center_keys_by_case={},
        document_types=set(),
        video_ids=[],
    )


def _record_center(
    media: _PreviewMedia,
    *,
    case_id: int,
    center: object | None,
) -> None:
    option = _center_option(center)
    if option is None:
        return
    media.center_options[option["key"]] = option
    media.center_keys_by_case.setdefault(case_id, set()).add(option["key"])


def _collect_preview_reports(
    media: _PreviewMedia,
    *,
    preview_case_qs: QuerySet[PatientExamination],
    request: Any | None,
    cohort_id: int | None = None,
) -> None:
    reports = _eligible_report_queryset(cohort_id).filter(
        _report_case_filter(preview_case_qs)
    )
    for report in reports:
        case_id = _report_case_id(report)
        if case_id is None or not _field_file_available(report.processed_file):
            continue
        document_type = _report_document_type(report)
        if document_type:
            media.document_types.add(document_type)
        _record_center(media, case_id=case_id, center=report.center)
        media.reports_by_case.setdefault(case_id, []).append(
            {
                "id": report.pk,
                "patient_examination_id": case_id,
                "document_type": document_type,
                "stream_url": build_absolute_media_url(
                    request,
                    build_pdf_stream_path(report.pk, file_type="processed"),
                ),
                "availability": "local",
            }
        )


def _collect_preview_videos(
    media: _PreviewMedia,
    *,
    preview_case_qs: QuerySet[PatientExamination],
    request: Any | None,
) -> None:
    videos = _eligible_video_queryset().filter(_video_case_filter(preview_case_qs))
    for video in videos:
        case_id = _video_case_id(video)
        if case_id is None or not _field_file_available(video.processed_file):
            continue
        media.video_ids.append(video.pk)
        _record_center(media, case_id=case_id, center=video.center)
        media.videos_by_case.setdefault(case_id, []).append(
            {
                "id": video.pk,
                "patient_examination_id": case_id,
                "stream_url": build_absolute_media_url(
                    request,
                    build_video_hls_playlist_path(video.pk, file_type="processed"),
                ),
                "availability": "local",
            }
        )


def _collect_preview_media(
    preview_case_ids: list[int],
    *,
    request: Any | None,
    cohort_id: int | None = None,
) -> _PreviewMedia:
    media = _empty_preview_media()
    if not preview_case_ids:
        return media
    preview_case_qs = PatientExamination.objects.filter(pk__in=preview_case_ids)
    _collect_preview_reports(
        media,
        preview_case_qs=preview_case_qs,
        request=request,
        cohort_id=cohort_id,
    )
    _collect_preview_videos(
        media,
        preview_case_qs=preview_case_qs,
        request=request,
    )
    return media


def _annotations_by_video(video_ids: list[int]) -> dict[int, list[str]]:
    annotations_by_video: dict[int, list[str]] = {}
    annotations = (
        ImageClassificationAnnotation.objects.filter(
            frame__video_id__in=video_ids,
            value=True,
        )
        .values_list("frame__video_id", "label__name")
        .distinct()
    )
    for video_id, label_name in annotations:
        annotations_by_video.setdefault(video_id, []).append(str(label_name))
    return annotations_by_video


def _examination_date(patient_examination: PatientExamination) -> str | None:
    if patient_examination.date_start is None:
        return None
    return patient_examination.date_start.isoformat()


def _build_case_rows(
    preview_cases: list[PatientExamination],
    *,
    media: _PreviewMedia,
    findings_by_case: dict[int, list[PatientFindingHistoryData]],
    annotations_by_video: dict[int, list[str]],
    include_without_media: bool = False,
) -> list[StudyCaseRow]:
    examination_rows: list[StudyExaminationRow] = []
    reports: list[list[StudyReportRow]] = []
    videos: list[list[StudyMediaRow]] = []
    facts: list[tuple[str, list[int], list[int], list[str], list[str]]] = []
    for examination in preview_cases:
        case_id = examination.pk
        case_reports = media.reports_by_case.get(case_id, [])
        case_videos = media.videos_by_case.get(case_id, [])
        reports.append(case_reports)
        videos.append(case_videos)
        center_keys = list(media.center_keys_by_case.get(case_id, ()))
        if include_without_media and examination.patient.center is not None:
            center_keys.append(examination.patient.center.center_key)
        case_findings = findings_by_case.get(case_id, [])
        facts.append(
            (
                str(examination.patient.patient_hash or "").strip(),
                [report["id"] for report in case_reports],
                [video["id"] for video in case_videos],
                center_keys,
                [
                    name
                    for finding in case_findings
                    if (name := finding["finding_name"]) is not None
                ],
            )
        )
        examination_rows.append(
            {
                "patient_examination_id": case_id,
                "examination_name": str(
                    getattr(examination.examination, "name", "") or ""
                ).strip(),
                "examination_date": _examination_date(examination),
                "findings": case_findings,
            }
        )
    cases: list[StudyCaseRow] = []
    projections = native.project_study_cohort_cases(
        facts, annotations_by_video, include_without_media
    )
    for (
        indices,
        report_positions,
        video_positions,
        centers,
        findings,
        labels,
    ) in projections:
        latest = examination_rows[indices[0]]
        grouped_examinations = [examination_rows[index] for index in indices]
        cases.append(
            {
                "patient_examination_id": latest["patient_examination_id"],
                "patient_examination_ids": [
                    row["patient_examination_id"] for row in grouped_examinations
                ],
                "patient_id": int(preview_cases[indices[0]].patient.pk),
                "examination_name": latest["examination_name"],
                "examination_date": latest["examination_date"],
                "examinations": grouped_examinations,
                "center_keys": centers,
                "findings": findings,
                "annotation_labels": labels,
                "reports": [
                    reports[index][position] for index, position in report_positions
                ],
                "videos": [
                    videos[index][position] for index, position in video_positions
                ],
            }
        )
    return cases


def _query_scope_options(
    filtered_cases: QuerySet[PatientExamination],
    study_findings: set[str] | None = None,
) -> _ScopeOptions:
    scope_case_ids = cast(Any, Subquery(filtered_cases.values("pk")))
    findings = (
        sorted(study_findings)
        if study_findings is not None
        else list(
            PatientFinding.objects.filter(
                patient_examination_id__in=scope_case_ids,
                is_active=True,
            )
            .order_by("finding__name")
            .values_list("finding__name", flat=True)
            .distinct()
        )
    )
    examinations = list(
        filtered_cases.exclude(examination__name__isnull=True)
        .exclude(examination__name="")
        .order_by("examination__name")
        .values_list("examination__name", flat=True)
        .distinct()
    )
    annotation_labels = list(
        ImageClassificationAnnotation.objects.filter(
            value=True,
            frame__video__state__anonymization_validated=True,
            frame__video__state__processed_file_sha256__gt="",
        )
        .exclude(frame__video__processed_file="")
        .filter(Q(frame__video__examination_id__in=scope_case_ids))
        .order_by("label__name")
        .values_list("label__name", flat=True)
        .distinct()
    )
    return _ScopeOptions(
        examinations=examinations,
        findings=findings,
        annotation_labels=annotation_labels,
    )


def _record_scope_center(
    center_options: dict[str, StudyCenterOption],
    center: object | None,
) -> None:
    option = _center_option(center)
    if option is not None:
        center_options[option["key"]] = option


def _extend_scope_taxonomy(
    media: _PreviewMedia,
    *,
    reports: QuerySet[RawPdfFile],
    videos: QuerySet[VideoFile],
) -> None:
    for report in reports:
        document_type = _report_document_type(report)
        if document_type:
            media.document_types.add(document_type)
        _record_scope_center(media.center_options, report.center)
    for video in videos:
        _record_scope_center(media.center_options, video.center)


def _build_study_options(
    media: _PreviewMedia,
    *,
    scope_options: _ScopeOptions,
) -> StudyOptions:
    return {
        "centers": sorted(
            media.center_options.values(),
            key=lambda item: item["label"],
        ),
        "examinations": [str(value) for value in scope_options.examinations],
        "document_types": sorted(media.document_types),
        "findings": [str(value) for value in scope_options.findings],
        "annotation_labels": [str(value) for value in scope_options.annotation_labels],
    }


def build_study_cohort_payload(
    filters: StudyCohortFilters,
    *,
    request: Any | None = None,
    case_scope: QuerySet[PatientExamination] | None = None,
    include_without_media: bool = False,
    cohort_id: int | None = None,
) -> StudyCohortPayload:
    if include_without_media and case_scope is None:
        raise ValueError(
            "Including examinations without media requires an explicit authorized scope"
        )
    scope = _build_cohort_scope(
        filters,
        case_scope=case_scope,
        include_without_media=include_without_media,
        cohort_id=cohort_id,
    )
    preview_case_ids = [case.pk for case in scope.preview_cases]
    media = _collect_preview_media(
        preview_case_ids, request=request, cohort_id=cohort_id
    )
    findings_by_case = get_patient_finding_summaries(preview_case_ids)
    annotations_by_video = _annotations_by_video(media.video_ids)
    cases = _build_case_rows(
        scope.preview_cases,
        media=media,
        findings_by_case=findings_by_case,
        annotations_by_video=annotations_by_video,
        include_without_media=include_without_media,
    )
    study_findings: set[str] | None = None
    if filters.preferred_report_profession is not None:
        # Preview and its dropdown use the same study finding names as the SQL filter.
        selected = with_study_record(
            scope.filtered_cases, filters.preferred_report_profession
        ).annotate(
            selected_names=Func(
                F("study_source_record"),
                Value("$.patient_findings[*].finding"),
                function="jsonb_path_query_array",
                output_field=JSONField(),
            )
        )
        preview_ids = set(preview_case_ids)
        names_by_case: dict[int, list[str]] = {}
        study_findings = set()
        for pk, names in selected.values_list("pk", "selected_names").iterator(
            chunk_size=200
        ):
            study_findings.update(names)
            if pk in preview_ids:
                names_by_case[pk] = names
        for case in cases:
            case["findings"] = sorted(
                {
                    name
                    for pk in case["patient_examination_ids"]
                    for name in names_by_case[pk]
                }
            )
            for examination_row in case["examinations"]:
                examination_row["study_finding_names"] = names_by_case[
                    examination_row["patient_examination_id"]
                ]
    scope_options = _query_scope_options(scope.filtered_cases, study_findings)
    # Include taxonomy values from the complete filtered scope, not only the preview page.
    _extend_scope_taxonomy(
        media,
        reports=scope.reports,
        videos=scope.videos,
    )

    return {
        "schema_version": "1.1",
        "filters": _serialize_filters(filters),
        "summary": scope.summary,
        "cases": cases,
        "options": _build_study_options(media, scope_options=scope_options),
    }
