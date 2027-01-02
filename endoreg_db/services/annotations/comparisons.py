"""Read-only comparisons of existing practitioner tracks, never shared edits."""

from collections.abc import Mapping
from typing import cast

from django.db.models import Q, QuerySet
from lx_dtypes.models.contracts.dtypes_record_persistence import (
    parse_dtypes_record_persistence_payload,
)

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.label.annotation.image_classification import (
    ImageClassificationAnnotation,
)
from endoreg_db.models.label.label_video_segment.label_video_segment import (
    LabelVideoSegment,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.report.patient_examination_report import PatientExaminationReport
from endoreg_db.schemas.annotation_comparisons import (
    AnnotationComparison,
    FindingComparison,
    SegmentLabelHint,
    VideoComparison,
)
from endoreg_db.services.annotations.segment_identity import (
    PREDICTION_INFORMATION_SOURCE_NAMES,
    is_segment_derived_external_annotation_id,
    manual_annotation_filter,
)
from endoreg_db.services.reports.finding_review import annotation_mapping as _mapping
from endoreg_db.services.reports.finding_review import segment_label_hints
from endoreg_db.services.video_files._time import (
    timeline_mapping_from_source,
    video_source_timeline,
)
from endoreg_db.utils.video.timeline import (
    VideoTimelineMappingError,
    frame_durations,
)


def human_annotations() -> QuerySet[ImageClassificationAnnotation]:
    return (
        ImageClassificationAnnotation.objects.filter(
            manual_annotation_filter(),
            annotator__isnull=False,
        )
        .exclude(annotator="")
        .exclude(information_source__name__in=PREDICTION_INFORMATION_SOURCE_NAMES)
        .exclude(information_source__information_source_types__name="prediction")
        .distinct()
    )


def compare_annotations(
    practitioner: str,
    own: Mapping[tuple[int, str], bool],
    other: Mapping[tuple[int, str], bool],
    durations: Mapping[int, float],
) -> AnnotationComparison:
    measures = native.compare_frame_annotation_tracks(
        own if isinstance(own, dict) else dict(own),
        other if isinstance(other, dict) else dict(other),
        durations if isinstance(durations, dict) else dict(durations),
    )
    return AnnotationComparison(practitioner, *measures)


def compare_findings(
    practitioner: str,
    source: str,
    own: set[str],
    other: set[str],
    report: int | None = None,
) -> FindingComparison:
    matching, own_only, other_only, overlap = native.compare_annotation_findings(
        own, other
    )
    return FindingComparison(
        practitioner,
        source,
        report,
        matching,
        own_only,
        other_only,
        overlap,
    )


def _durations(video: VideoFile) -> dict[int, float]:
    # Never infer a variable frame duration from nominal frames per second.
    timestamps = {
        int(number): float(timestamp)
        for number, timestamp in video.frames.filter(
            timestamp__isnull=False
        ).values_list("frame_number", "timestamp")
    }
    try:
        timeline = video_source_timeline(video)
    except VideoTimelineMappingError:
        return {}
    if timeline is not None:
        mapping = timeline_mapping_from_source(timeline)
        return frame_durations(
            timestamps,
            terminal_frame_number=mapping.frame_count,
            terminal_timestamp=mapping.end_timestamp_seconds,
        )
    return frame_durations(timestamps)


def _compare_peers(
    principal: str, finding_sets: dict[str, set[str]], result: VideoComparison
) -> set[str]:
    own = finding_sets.get(principal, set())
    if not own:
        result.unavailable.append("no_mapped_positive_findings")
        return own
    for author in sorted(finding_sets.keys() - {principal}):
        if peers := finding_sets[author]:
            result.findings.append(compare_findings(author, "annotations", own, peers))
        else:
            result.unavailable.append("peer_without_mapped_positive_findings")
    return own


def _compare_clinical_findings(
    video: VideoFile,
    principal: str,
    reports: QuerySet[PatientExaminationReport],
    tracks: dict[str, dict[tuple[int, str], bool]],
    modalities: dict[str, set[tuple[str, str]]],
    result: VideoComparison,
) -> VideoComparison:
    examination = video.examination
    if examination is None and video.sensitive_meta is not None:
        examination = video.sensitive_meta.pseudo_examination
    if examination is None:
        result.unavailable.append("missing_examination")
        return result
    module, version = (
        examination.knowledge_base_module,
        examination.knowledge_base_version,
    )
    if not module or not version:
        result.unavailable.append("missing_terminology")
        return result
    mapping = _mapping(str(module), str(version))
    if mapping is None:
        result.unavailable.append("missing_mapping")
        return result
    finding_sets, result.unmapped = native.project_annotation_findings(
        tracks,
        modalities,
        [
            (rule.label, list(rule.modalities), rule.finding_name)
            for rule in mapping.mappings
        ],
        principal,
    )
    own_findings = _compare_peers(principal, finding_sets, result)
    for report in (
        reports.filter(
            patient_examination=examination,
            status=PatientExaminationReport.Status.FINAL,
            is_active=True,
        )
        .select_related("finalized_by")
        .order_by("pk")
    ):
        if report.finalized_by is None or report.dtypes_record is None:
            result.unavailable.append("report_missing_attribution_or_snapshot")
            continue
        author = str(report.finalized_by.username)
        snapshot = parse_dtypes_record_persistence_payload(report.dtypes_record)
        if (snapshot.knowledge_base_module, snapshot.knowledge_base_version) != (
            module,
            version,
        ):
            result.unavailable.append("report_terminology_mismatch")
            continue
        for index, finding in enumerate(snapshot.patient_findings):
            labels = segment_label_hints(mapping, finding)
            if labels:
                result.segment_label_hints.append(
                    SegmentLabelHint(
                        cast(int, report.pk), index, finding.finding, labels
                    )
                )
        if author == principal or not own_findings:
            continue
        result.findings.append(
            compare_findings(
                author,
                "report",
                own_findings,
                {item.finding for item in snapshot.patient_findings},
                cast(int, report.pk),
            )
        )
    result.unavailable = sorted(set(result.unavailable))
    return result


def video_comparisons(
    video: VideoFile,
    *,
    principal: str,
    reports: QuerySet[PatientExaminationReport],
) -> VideoComparison:
    result = VideoComparison(video=int(video.pk))
    observations: list[tuple[str, int, str, bool, bool]] = []
    for author, number, label, value, external in (
        human_annotations()
        .filter(frame__video=video)
        .values_list(
            "annotator",
            "frame__frame_number",
            "label__name",
            "value",
            "external_annotation_id",
        )
    ):
        if not str(author).strip():
            continue
        observations.append(
            (
                str(author),
                int(number),
                str(label),
                bool(value),
                bool(value) and is_segment_derived_external_annotation_id(external),
            )
        )
    tracks, conflicts, modalities, result.conflicts = native.annotation_tracks(
        observations
    )
    del observations
    own = tracks.get(principal, {})
    durations = _durations(video)
    for author in sorted(tracks.keys() - {principal}):
        ambiguous = conflicts.get(principal, set()) | conflicts[author]
        result.annotations.append(
            compare_annotations(
                author,
                {key: value for key, value in own.items() if key not in ambiguous},
                {
                    key: value
                    for key, value in tracks[author].items()
                    if key not in ambiguous
                },
                durations,
            )
        )

    # Keep prediction runs separate and reuse the same positive label-time metric.
    predictions: list[tuple[int | None, str, int, int]] = []
    for run, label, start, end in LabelVideoSegment.objects.filter(
        Q(prediction_meta__isnull=False) | Q(source__name="prediction"),
        video_file=video,
    ).values_list(
        "prediction_meta_id", "label__name", "start_frame_number", "end_frame_number"
    ):
        if label is None:
            result.unavailable.append("prediction_missing_label")
            continue
        predictions.append((run, str(label), start, end))
    for run, track in native.annotation_predictions(
        predictions, conflicts.get(principal, set())
    ):
        result.predictions.append(
            compare_annotations(
                f"KI-Lauf {run}" if run is not None else "KI ohne Laufzuordnung",
                own,
                track,
                durations,
            )
        )

    return _compare_clinical_findings(
        video, principal, reports, tracks, modalities, result
    )
