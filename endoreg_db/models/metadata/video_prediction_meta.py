from __future__ import annotations
import json
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Protocol, cast, Any
from typing import Optional

import numpy as np
import numpy.typing as npt
from django.db import models

from endoreg_db.utils.hashs import new_streaming_file_digest
from endoreg_db.models.label.label_set import LabelSet
from endoreg_db.models.label.label_video_segment.label_video_segment import (
    LabelVideoSegment,
)
from endoreg_db.services.video_files.frame_coordinates import (
    smooth_prediction_confidences,
    prediction_segments,
)


logger = logging.getLogger(__name__)

DEFAULT_WINDOW_SIZE_IN_SECONDS_FOR_RUNNING_MEAN = 1.5
DEFAULT_VIDEO_SEGMENT_LENGTH_THRESHOLD_IN_S = 1.0

if TYPE_CHECKING:
    from endoreg_db.models.label.label import Label

    from ..media.video.video_file import VideoFile


class _InformationSourceManagerLike(Protocol):
    def get_or_create_by_name(self, name: str) -> tuple[object, bool]: ...


class _NamedModelMeta(Protocol):
    name: str


PredictionArray = npt.NDArray[np.float64]
ConfidenceArray = npt.NDArray[np.float64]


# Version 1 stores a SHA-256 checksum followed by one binary byte per cell.
# Shape comes from the associated video and labels, never from untrusted bytes.
_ARRAY_PREFIX = b"EndoRegPrediction\x01"
_CHECKSUM_SIZE = 32
_MAX_CELLS = (256 * 1024**2) // np.dtype(np.float64).itemsize


def _confidence_array_from_predictions(
    predictions: Iterable[tuple[int, float | None]],
    *,
    num_frames: int,
) -> ConfidenceArray:
    confidences = np.empty(num_frames, dtype=np.float64)
    count = 0
    for frame_num, confidence in predictions:
        if frame_num != count or count >= num_frames:
            raise ValueError("Expected exactly one ordered prediction per frame")
        if confidence is None or not 0 <= confidence <= 1:
            raise ValueError("Prediction confidence must be a probability")
        confidences[count] = confidence
        count += 1
    if count != num_frames:
        raise ValueError("Missing frame predictions")
    return confidences


class VideoPredictionMeta(models.Model):
    """
    Stores metadata about predictions made by a model for a specific video.

    Must be associated with exactly one `VideoFile`.
    """

    model_meta: models.ForeignKey[Any] = models.ForeignKey(
        "ModelMeta", on_delete=models.CASCADE
    )
    date_created: models.DateTimeField[Any, Any] = models.DateTimeField(
        auto_now_add=True
    )
    date_modified: models.DateTimeField[Any, Any] = models.DateTimeField(auto_now=True)
    prediction_array: models.BinaryField[Any, Any] = models.BinaryField(
        blank=True, null=True
    )

    video_file: models.ForeignKey[Any] = models.ForeignKey(
        "VideoFile",
        on_delete=models.CASCADE,
        related_name="video_prediction_meta",
        null=False,
        blank=False,
    )

    if TYPE_CHECKING:
        label_video_segments: "models.Manager[LabelVideoSegment]"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["model_meta", "video_file"],
                name="unique_prediction_per_video_model",
            )
        ]
        indexes = [
            models.Index(fields=["model_meta", "video_file"]),
        ]

    @property
    def video_file_safe(self) -> "VideoFile":
        """Returns the associated VideoFile instance."""
        video_file = self.video_file
        if not video_file:
            raise ValueError("VideoPredictionMeta is not associated with a VideoFile.")
        return video_file

    def get_video(self) -> "VideoFile":
        """Returns the associated VideoFile instance."""
        if self.video_file:
            return self.video_file
        else:
            raise ValueError("VideoPredictionMeta is not associated with a VideoFile.")

    def __str__(self):
        model_meta_name = cast(_NamedModelMeta, self.model_meta).name
        try:
            video_obj = self.get_video()
            return f"Prediction Meta for Video {video_obj.raw_video_hash} - {model_meta_name}"
        except ValueError:
            return (
                f"Prediction Meta {self.pk} (Error: No VideoFile) - {model_meta_name}"
            )
        except Exception as e:
            logger.warning(
                "Error generating string representation for VideoPredictionMeta %s: %s",
                self.pk,
                e,
            )
            return f"Prediction Meta {self.pk} (Error: {e})"

    def get_labelset(self) -> Optional["LabelSet"]:
        """Get the labelset associated with the model."""
        return self.model_meta.labelset

    def get_label_list(self) -> list["Label"]:
        """Get the ordered list of labels from the model's labelset."""
        labelset = self.get_labelset()
        if labelset:
            return labelset.get_labels_in_order()
        return []

    def _prediction_dimensions(self) -> tuple[int, list["Label"]]:
        count = self.get_video().frame_count
        labels = self.get_label_list()
        if not count or count < 0 or not labels or count * len(labels) > _MAX_CELLS:
            raise ValueError("Invalid or oversized prediction array dimensions")
        return count, labels

    def _prediction_checksum(
        self, count: int, labels: list["Label"], values: bytes | memoryview
    ) -> bytes:
        video = self.get_video()
        identity = (
            video.pk,
            video.processed_video_hash,
            self.model_meta.pk,
            count,
            [(label.pk, label.name) for label in labels],
        )
        digest = new_streaming_file_digest()
        digest.update(_ARRAY_PREFIX)
        digest.update(json.dumps(identity, separators=(",", ":")).encode())
        digest.update(values)
        return bytes.fromhex(digest.hexdigest())

    def save_prediction_array(self, prediction_array: PredictionArray) -> None:
        """Persist a bounded binary decision matrix in frame-major order."""
        count, labels = self._prediction_dimensions()
        if (
            prediction_array.shape != (count, len(labels))
            or prediction_array.dtype != np.float64
        ):
            raise ValueError(
                "Expected a float64 prediction matrix aligned to frames and labels"
            )
        if not ((prediction_array == 0) | (prediction_array == 1)).all():
            raise ValueError("Prediction decisions must be binary")
        values = prediction_array.astype(np.uint8).tobytes()
        checksum = self._prediction_checksum(count, labels, values)
        self.prediction_array = _ARRAY_PREFIX + checksum + values
        self.save(update_fields=["prediction_array", "date_modified"])

    def get_prediction_array(self) -> PredictionArray | None:
        """Reject legacy or damaged data without deserializing or overwriting it."""
        if self.prediction_array is None:
            return None
        payload = memoryview(self.prediction_array)
        if bytes(payload[: len(_ARRAY_PREFIX)]) != _ARRAY_PREFIX:
            raise ValueError(
                "Unsupported prediction array format. Regenerate from verified scores with calculate_prediction_array()."
            )
        count, labels = self._prediction_dimensions()
        offset = len(_ARRAY_PREFIX) + _CHECKSUM_SIZE
        if len(payload) != offset + count * len(labels):
            raise ValueError("Prediction array length does not match frames and labels")
        values = payload[offset:]
        if bytes(payload[len(_ARRAY_PREFIX) : offset]) != self._prediction_checksum(
            count, labels, values
        ):
            raise ValueError("Prediction array checksum or source identity mismatch")
        decisions = np.frombuffer(values, dtype=np.uint8)
        if decisions.max() > 1:
            raise ValueError("Prediction decisions must be binary")
        return decisions.reshape(count, len(labels)).astype(np.float64)

    def calculate_prediction_array(
        self, window_size_in_seconds: Optional[int] = None
    ) -> None:
        """
        Fetches all predictions for the associated video, labelset, and model meta,
        applies smoothing, and saves the resulting binary prediction array.

        To replace legacy data, first verify that the stored scores came from
        this model and video generation. Rerun inference if provenance is unknown.
        Incomplete or ambiguous scores abort before replacing the old array.
        """
        from endoreg_db.models.label.annotation.image_classification import (
            ImageClassificationAnnotation,
        )

        video_obj = self.get_video()
        model_meta = self.model_meta
        num_frames, label_list = self._prediction_dimensions()
        prediction_array: PredictionArray = np.zeros(
            (num_frames, len(label_list)), dtype=np.float64
        )

        base_pred_qs = ImageClassificationAnnotation.objects.filter(
            model_meta=model_meta, frame__video=video_obj
        )

        for i, label in enumerate(label_list):
            predictions = cast(
                Iterable[tuple[int, float | None]],
                base_pred_qs.filter(label=label)
                .order_by("frame__frame_number")
                .values_list("frame__frame_number", "float_value")
                .iterator(),
            )
            confidences = _confidence_array_from_predictions(
                predictions,
                num_frames=num_frames,
            )

            smooth_confidences = self.apply_running_mean(
                confidences, window_size_in_seconds
            )
            binary_predictions = smooth_confidences > 0.5
            prediction_array[:, i] = binary_predictions

        self.save_prediction_array(prediction_array)
        logger.info(f"Calculated and saved prediction array for {self}")

    def apply_running_mean(
        self,
        confidence_array: ConfidenceArray,
        window_size_in_seconds: Optional[float] = None,
    ) -> ConfidenceArray:
        return smooth_prediction_confidences(
            self.get_video(),
            confidence_array,
            DEFAULT_WINDOW_SIZE_IN_SECONDS_FOR_RUNNING_MEAN
            if window_size_in_seconds is None
            else window_size_in_seconds,
        )

    def create_video_segments_for_label(
        self, segments: list[tuple[int, int]], label: "Label"
    ):
        """
        Creates LabelVideoSegment instances for the given label and segments.
        """
        from endoreg_db.models.other.information_source import InformationSource

        video_obj = self.get_video()
        information_source, _ = cast(
            _InformationSourceManagerLike, InformationSource.objects
        ).get_or_create_by_name("prediction")

        segments_to_create: list[LabelVideoSegment] = []
        for start_frame, end_frame in segments:
            segment_data: dict[str, object] = {
                "start_frame_number": start_frame,
                "end_frame_number": end_frame,
                "source": information_source,
                "label": label,
                "prediction_meta": self,
                "video_file": video_obj,
            }
            if not LabelVideoSegment.objects.filter(
                video_file=video_obj,
                prediction_meta=self,
                label=label,
                start_frame_number=start_frame,
                end_frame_number=end_frame,
            ).exists():
                segments_to_create.append(LabelVideoSegment(**segment_data))

        if segments_to_create:
            LabelVideoSegment.objects.bulk_create(segments_to_create)
            logger.info(
                f"Created {len(segments_to_create)} video segments for label '{label.name}' in {video_obj}."
            )
        else:
            logger.info(
                f"No new video segments needed for label '{label.name}' in {video_obj}."
            )

    def _get_or_calculate_prediction_array(self) -> PredictionArray | None:
        prediction_array = self.get_prediction_array()
        if prediction_array is not None:
            return prediction_array

        logger.info("Prediction array not found for %s. Calculating...", self)
        self.calculate_prediction_array()
        prediction_array = self.get_prediction_array()
        if prediction_array is None:
            logger.error(
                "Failed to get or calculate prediction array for %s. "
                "Cannot create segments.",
                self,
            )
        return prediction_array

    def create_video_segments(
        self, segment_length_threshold_in_s: Optional[float] = None
    ) -> None:
        """
        Generates LabelVideoSegments based on the stored prediction array.
        """
        if segment_length_threshold_in_s is None:
            segment_length_threshold_in_s = DEFAULT_VIDEO_SEGMENT_LENGTH_THRESHOLD_IN_S

        label_list = self.get_label_list()

        prediction_array = self._get_or_calculate_prediction_array()
        if prediction_array is None:
            return

        if prediction_array.shape[1] != len(label_list):
            logger.warning(
                f"Prediction array shape {prediction_array.shape} incompatible with label list length {len(label_list)} for {self}."
            )
            return

        for label, segments in zip(
            label_list,
            prediction_segments(
                self.get_video(), prediction_array, segment_length_threshold_in_s
            ),
            strict=True,
        ):
            if segments:
                self.create_video_segments_for_label(segments, label)
