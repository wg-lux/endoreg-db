# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Protocol, cast
from collections.abc import Mapping, Sequence

from django.db import transaction
from django.db.models import Q

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from endoreg_db.models.other.information_source import InformationSource
    from endoreg_db.models.label.label import Label
    from endoreg_db.models.label.label_video_segment.label_video_segment import (
        LabelVideoSegment,
    )
    from endoreg_db.models.metadata.video_prediction_meta import VideoPredictionMeta
    from endoreg_db.models.media.frame.frame import Frame
    from endoreg_db.models.media.video.video_file import VideoFile

logger = logging.getLogger(__name__)


class PredictionSegmentMaterializationError(RuntimeError):
    """Raised when a prediction result cannot be persisted completely."""


class _InformationSourceManagerLike(Protocol):
    def get_or_create_by_name(
        self, name: str, **defaults: object
    ) -> tuple["InformationSource", bool]: ...


class _LabelManagerLike(Protocol):
    def resolve_by_name(
        self, name: str, *, case_insensitive: bool = False
    ) -> "Label | None": ...


def convert_sequences_to_db_segments(
    video: "VideoFile",
    sequences: Mapping[str, Sequence[tuple[int, int]]],
    video_prediction_meta: "VideoPredictionMeta",
) -> None:
    """
    Converts predicted sequences into LabelVideoSegment database objects
    and ensures their corresponding state objects are created.
    """
    from endoreg_db.models.other.information_source import InformationSource

    from endoreg_db.models.label.label import Label
    from endoreg_db.models.label.label_video_segment.label_video_segment import (
        LabelVideoSegment,
    )

    logger.info(
        "Converting sequences to LabelVideoSegments for video %s, prediction meta %s",
        video.raw_video_hash,
        video_prediction_meta.pk,
    )
    created_count = 0
    skipped_count = 0
    state_created_count = 0

    processed_labels: set[str] = set()
    expected_segments: set[tuple[int, int, int]] = set()
    segments_to_create: list[tuple[LabelVideoSegment, tuple[int, int, int]]] = []
    prediction_source, _ = cast(
        _InformationSourceManagerLike, InformationSource.objects
    ).get_or_create_by_name("prediction")

    for label_name, sequence_list in sequences.items():
        if not sequence_list:
            continue

        processed_labels.add(label_name)

        label: Label | None = None
        model_meta = getattr(video_prediction_meta, "model_meta", None)
        labelset = getattr(model_meta, "labelset", None)
        if labelset is not None:
            label = cast(
                Label | None,
                labelset.labels.filter(name=label_name).order_by("pk").first(),
            )
        if label is None:
            label = cast(_LabelManagerLike, Label.objects).resolve_by_name(
                label_name, case_insensitive=True
            )
        if label is None:
            raise PredictionSegmentMaterializationError(
                "no LabelVideoSegment rows could be materialized for unresolved "
                f"prediction label {label_name!r}."
            )

        for start_frame, end_frame in sequence_list:
            if start_frame >= end_frame or start_frame < 0:
                raise PredictionSegmentMaterializationError(
                    "Invalid prediction sequence for "
                    f"{label_name!r}: start={start_frame}, end={end_frame}."
                )
            identity = (int(label.pk), int(start_frame), int(end_frame))
            if identity in expected_segments:
                skipped_count += 1
                continue
            expected_segments.add(identity)
            segments_to_create.append(
                (
                    LabelVideoSegment(
                        video_file=video,
                        label=label,
                        start_frame_number=start_frame,
                        end_frame_number=end_frame,
                        source=prediction_source,
                        prediction_meta=video_prediction_meta,
                    ),
                    identity,
                )
            )

    with transaction.atomic():
        existing_segments = LabelVideoSegment.objects.filter(
            video_file=video,
            prediction_meta=video_prediction_meta,
            label__name__in=processed_labels,
        )
        existing_identities = {
            (int(label_id), int(start_frame), int(end_frame))
            for label_id, start_frame, end_frame in existing_segments.values_list(
                "label_id", "start_frame_number", "end_frame_number"
            )
        }
        pending_segments = [
            segment
            for segment, identity in segments_to_create
            if identity not in existing_identities
        ]
        if pending_segments:
            LabelVideoSegment.objects.bulk_create(pending_segments)
            created_count = len(pending_segments)

        materialized_segments = LabelVideoSegment.objects.filter(
            video_file=video,
            prediction_meta=video_prediction_meta,
            label__name__in=processed_labels,
        )
        materialized_identities = {
            (int(label_id), int(start_frame), int(end_frame))
            for label_id, start_frame, end_frame in materialized_segments.values_list(
                "label_id", "start_frame_number", "end_frame_number"
            )
        }
        missing_segments = expected_segments - materialized_identities
        if missing_segments:
            raise PredictionSegmentMaterializationError(
                "Prediction segment materialization was incomplete; missing "
                f"identities: {sorted(missing_segments)!r}."
            )

        for segment in materialized_segments:
            _state, created = segment.get_or_create_state()
            if created:
                state_created_count += 1

    logger.info(
        "LabelVideoSegment conversion finished for video %s. Segments Created: %d, Skipped: %d. States Created: %d",
        video.raw_video_hash,
        created_count,
        skipped_count,
        state_created_count,
    )


def get_outside_segments(
    video: "VideoFile",
    outside_label_name: str = "outside",
    only_validated: bool = False,
) -> "QuerySet[LabelVideoSegment]":
    """Gets LabelVideoSegments marked with the 'outside' label."""
    from endoreg_db.models.label.label_video_segment.label_video_segment import (
        LabelVideoSegment,
    )

    segments = LabelVideoSegment.objects.filter(
        video_file=video,
        label__name__iexact=outside_label_name,
    )
    return segments.filter(state__is_validated=True) if only_validated else segments


def get_outside_frames(
    video: "VideoFile",
    outside_label_name: str = "outside",
    only_validated: bool = False,
) -> "QuerySet[Frame]":
    """
    Gets a QuerySet of all unique Frame objects that fall within any segment
    labeled with the specified 'outside_label_name'.
    """
    outside_segments = get_outside_segments(
        video,
        outside_label_name,
        only_validated=only_validated,
    )

    q_objects = Q(
        image_classification_annotations__label__name__iexact=outside_label_name,
        image_classification_annotations__value=True,
    )
    for segment in outside_segments:
        q_objects |= Q(
            frame_number__gte=segment.start_frame_number,
            frame_number__lte=segment.end_frame_number,
        )

    return video.frames.filter(q_objects).distinct().order_by("frame_number")
