from __future__ import annotations

"""
Video Examination Serializer

Serializes PatientExamination instances that are associated with VideoFile records.
This allows frontend components like VideoExaminationAnnotation.vue to display
and manage examinations within the video annotation workflow.
"""

from datetime import datetime
from typing import Never, cast

from lx_dtypes.models.contracts import (
    VideoExaminationFindingData,
    VideoExaminationFindingPayload,
    dump_video_examination_finding_payload,
)
from rest_framework import serializers

from endoreg_db.models.medical.finding.finding import Finding
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.medical.patient.patient_finding import PatientFinding


class _RetiredVideoExaminationWrite(serializers.Serializer[PatientExamination]):
    def _reject(self, *_args: object, **_kwargs: object) -> Never:
        raise serializers.ValidationError(
            "Video-based writes are retired. Use PatientExaminationSerializer "
            "with an explicitly authorized patient."
        )

    validate = create = update = _reject


class VideoExaminationCreateSerializer(_RetiredVideoExaminationWrite):
    """Deprecated import for callers migrating away from video-based creation."""


class VideoExaminationUpdateSerializer(_RetiredVideoExaminationWrite):
    """Deprecated import for callers migrating away from video-based updates."""


class VideoExaminationSerializer(serializers.ModelSerializer[PatientExamination]):
    """
    Serializer for video-based patient examinations.

    Exposes examination data within the context of video annotation:
    - Basic examination metadata (type, date, hash)
    - Related patient information (anonymized)
    - Video reference
    - Associated findings
    """

    # Custom fields for frontend compatibility
    examination_name = serializers.CharField(source="examination.name", read_only=True)
    # German display name; null when the catalogue carries none.
    examination_name_de = serializers.CharField(
        source="examination.name_de", read_only=True, allow_null=True
    )
    examination_id = serializers.IntegerField(source="examination.id", read_only=True)
    video_id = serializers.SerializerMethodField()
    video_ids = serializers.SerializerMethodField()
    patient_id = serializers.IntegerField(read_only=True)

    # Nested findings data
    findings = serializers.SerializerMethodField()

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]
        model = PatientExamination
        fields = [
            "id",
            "examination_id",
            "examination_name",
            "examination_name_de",
            "video_id",
            "video_ids",
            "patient_id",
            "date_start",
            "date_end",
            "findings",
        ]
        read_only_fields = ["patient_id"]

    def get_findings(
        self, obj: PatientExamination
    ) -> list[VideoExaminationFindingData]:
        """
        Return serialized findings associated with this examination.

        Args:
            obj: PatientExamination instance

        Returns:
            list of finding dictionaries with basic metadata
        """
        patient_findings = obj.get_findings().select_related("finding")
        return [
            self._serialize_finding(patient_finding)
            for patient_finding in patient_findings
        ]

    def get_video_ids(self, obj: PatientExamination) -> list[int]:
        return sorted(int(video.pk) for video in obj.video_files.all())

    def get_video_id(self, obj: PatientExamination) -> int | None:
        video_ids = self.get_video_ids(obj)
        return video_ids[0] if len(video_ids) == 1 else None

    @staticmethod
    def _serialize_finding(
        patient_finding: PatientFinding,
    ) -> VideoExaminationFindingData:
        finding = cast(Finding | None, getattr(patient_finding, "finding", None))
        payload = VideoExaminationFindingPayload(
            id=cast(int, patient_finding.pk),
            finding_id=cast(int, finding.pk) if finding is not None else None,
            finding_name=cast(str, getattr(finding, "name"))
            if finding is not None
            else None,
            created_at=cast(
                datetime | None, getattr(patient_finding, "created_at", None)
            ),
        )
        return dump_video_examination_finding_payload(payload)
