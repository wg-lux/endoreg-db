from __future__ import annotations

from typing import TypedDict, cast

from lx_dtypes.models.contracts.hub_transfer import (
    HubTransferSensitiveMetaPayloadData as _SensitiveMetaPayload,
)
from lx_dtypes.models.contracts.hub_transfer import HubTransferStudyTransferPayload
from rest_framework import serializers

from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.hub.transfer_job import TransferJob
from endoreg_db.models.state.anonymization import (
    AnonymizationState,
    derive_report_anonymization_state,
    derive_video_anonymization_state,
)
from endoreg_db.schemas import (
    validate_transfer_processing_snapshot,
    validate_transfer_resource_rows,
)
from endoreg_db.services.hub.payloads import reject_transferred_identity_hashes


class _VideoFilePayload(TypedDict):
    raw_video_hash: str
    processed_video_hash: str


class _ReportFilePayload(TypedDict):
    pdf_hash: str


class TransferJobCreateSerializer(serializers.Serializer[dict[str, object]]):
    transfer_key = serializers.CharField(max_length=255)
    source_node_key = serializers.CharField(max_length=255)
    target_node_key = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
    )
    source_center_key = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
    )
    resource_kind = serializers.ChoiceField(choices=TransferJob.ResourceKind.choices)
    resource_hash = serializers.CharField(max_length=255)
    transfer_mode = serializers.ChoiceField(
        choices=TransferJob.TransferMode.choices,
        default=TransferJob.TransferMode.METADATA_ONLY,
    )
    processing_policy = serializers.ChoiceField(
        choices=TransferJob.ProcessingPolicy.choices,
        default=TransferJob.ProcessingPolicy.PRESERVE_PROCESSING_STATE,
    )
    processing_intent = serializers.ChoiceField(
        choices=TransferJob.ProcessingIntent.choices,
        default=TransferJob.ProcessingIntent.STATE_PRESERVATION,
    )
    cleanup_policy = serializers.ChoiceField(
        choices=TransferJob.CleanupPolicy.choices,
        default=TransferJob.CleanupPolicy.RETAIN_ALL,
    )
    payload_schema_version = serializers.CharField(max_length=32, default="1.0")
    resource_rows = serializers.JSONField(default=dict)
    processing_snapshot = serializers.JSONField(default=dict)
    provenance = serializers.JSONField(default=dict, required=False)

    _TRANSFER_ELIGIBLE_ANONYMIZATION_STATES = {AnonymizationState.VALIDATED}

    def validate_payload_schema_version(self, value: str) -> str:
        normalized = value.strip()
        if normalized != "7.0":
            raise serializers.ValidationError(
                "Only privacy-preserving hub payload_schema_version '7.0' is accepted."
            )
        return normalized

    def validate_source_node_key(self, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise serializers.ValidationError("source_node_key is required")
        if not NetworkNode.objects.filter(node_key=normalized, is_active=True).exists():
            raise serializers.ValidationError(
                f"Unknown active source_node_key: {normalized}"
            )
        return normalized

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        try:
            reject_transferred_identity_hashes(attrs)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        transfer_mode = str(attrs["transfer_mode"])
        self._validate_transfer_mode(transfer_mode)

        source_node = NetworkNode.objects.get(
            node_key=attrs["source_node_key"],
            is_active=True,
        )
        target_node = self._resolve_target_node(attrs)
        source_center = self._resolve_source_center(attrs, source_node=source_node)
        self._validate_source_center_ownership(
            source_node=source_node,
            source_center=source_center,
        )

        resource_rows = cast(dict[str, object], attrs.get("resource_rows", {}))
        self._validate_privacy_boundary(resource_rows)
        resource_kind = str(attrs["resource_kind"])
        self._validate_resource(
            resource_rows,
            resource_kind=resource_kind,
            resource_hash=attrs["resource_hash"],
            transfer_mode=transfer_mode,
        )
        self._validate_transfer_schemas(
            attrs,
            resource_rows=resource_rows,
            resource_kind=resource_kind,
        )

        validated_resource_rows = cast(
            dict[str, object], attrs.get("resource_rows", {})
        )
        if resource_kind == TransferJob.ResourceKind.VIDEO.value:
            self._validate_video_segment_source_scope(
                validated_resource_rows,
                source_node_key=source_node.node_key,
            )

        if resource_kind == TransferJob.ResourceKind.STUDY.value:
            try:
                HubTransferStudyTransferPayload.model_validate(
                    {
                        **attrs,
                        "source_center_key": source_center.center_key
                        if source_center
                        else "",
                        "target_node_key": target_node.node_key,
                    }
                )
            except ValueError as exc:
                raise serializers.ValidationError({"resource_rows": str(exc)}) from exc
        else:
            self._validate_sensitive_meta_linkage(validated_resource_rows)

        attrs["source_node"] = source_node
        attrs["target_node"] = target_node
        attrs["source_center"] = source_center
        return attrs

    @staticmethod
    def _validate_transfer_mode(transfer_mode: str) -> None:
        if transfer_mode in {
            TransferJob.TransferMode.METADATA_AND_RAW_MEDIA.value,
            TransferJob.TransferMode.METADATA_RAW_AND_PROCESSED_MEDIA.value,
        }:
            raise serializers.ValidationError(
                {
                    "transfer_mode": (
                        "Raw media transfer is not permitted. "
                        "Only anonymized metadata or anonymized processed media may be transferred."
                    )
                }
            )

    @staticmethod
    def _resolve_target_node(attrs: dict[str, object]) -> NetworkNode:
        target_node_key = str(attrs.get("target_node_key", "")).strip()
        if target_node_key:
            target_node = NetworkNode.objects.filter(
                node_key=target_node_key,
                is_active=True,
            ).first()
            if target_node is None:
                raise serializers.ValidationError(
                    {
                        "target_node_key": (
                            f"Unknown active target_node_key: {target_node_key}"
                        )
                    }
                )
            return target_node

        target_node = (
            NetworkNode.objects.filter(
                role=NetworkNode.Role.CENTRAL_HUB,
                is_active=True,
            )
            .order_by("pk")
            .first()
        )
        if target_node is None:
            raise serializers.ValidationError(
                {
                    "target_node_key": (
                        "No active central_hub network node is configured"
                    )
                }
            )
        return target_node

    @staticmethod
    def _resolve_source_center(
        attrs: dict[str, object],
        *,
        source_node: NetworkNode,
    ) -> Center | None:
        source_center_key = str(attrs.get("source_center_key", "")).strip()
        if source_center_key:
            source_center = Center.objects.filter(center_key=source_center_key).first()
            if source_center is None:
                raise serializers.ValidationError(
                    {"source_center_key": f"Unknown center_key: {source_center_key}"}
                )
            return source_center
        return source_node.owning_center

    @staticmethod
    def _validate_source_center_ownership(
        *,
        source_node: NetworkNode,
        source_center: Center | None,
    ) -> None:
        owning_center_id = getattr(source_node, "owning_center_id", None)
        resolved_source_center_id = getattr(source_center, "pk", None)
        if owning_center_id is None:
            raise serializers.ValidationError(
                {
                    "source_node_key": (
                        "The authenticated source node must have an owning center"
                    )
                }
            )
        if resolved_source_center_id != owning_center_id:
            raise serializers.ValidationError(
                {
                    "source_center_key": (
                        "source_center_key must match the authenticated "
                        "source node owning center"
                    )
                }
            )

    def _validate_transfer_schemas(
        self,
        attrs: dict[str, object],
        *,
        resource_rows: dict[str, object],
        resource_kind: str,
    ) -> None:
        try:
            attrs["resource_rows"] = validate_transfer_resource_rows(
                resource_rows,
                resource_kind=resource_kind,
            )
            attrs["processing_snapshot"] = validate_transfer_processing_snapshot(
                attrs.get("processing_snapshot", {})
            )
        except ValueError as exc:
            raise serializers.ValidationError({"resource_rows": str(exc)}) from exc

    def _validate_resource(
        self,
        resource_rows: dict[str, object],
        *,
        resource_kind: str,
        resource_hash: object,
        transfer_mode: str,
    ) -> None:
        if resource_kind == TransferJob.ResourceKind.VIDEO.value:
            self._validate_video_resource(
                resource_rows,
                resource_hash=resource_hash,
                transfer_mode=transfer_mode,
            )
        elif resource_kind == TransferJob.ResourceKind.REPORT.value:
            self._validate_report_resource(
                resource_rows,
                resource_hash=resource_hash,
                transfer_mode=transfer_mode,
            )

    def _validate_video_resource(
        self,
        resource_rows: dict[str, object],
        *,
        resource_hash: object,
        transfer_mode: str,
    ) -> None:
        video_file = cast(
            _VideoFilePayload | None,
            resource_rows.get("video_file"),
        )
        if video_file is None:
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        "resource_rows.video_file is required for video transfers"
                    )
                }
            )
        self._validate_video_hashes(
            video_file,
            resource_hash=resource_hash,
            transfer_mode=transfer_mode,
        )
        video_state_payload = cast(
            dict[str, object], resource_rows.get("video_state", {})
        )
        anonymization_status = self._resolve_video_anonymization_status(
            video_state_payload
        )
        self._validate_transfer_eligible_anonymization_status(
            anonymization_status=anonymization_status,
            resource_kind="video",
            state_payload=video_state_payload,
        )
        self._validate_processed_state_hash(
            video_state_payload,
            transfer_mode=transfer_mode,
            state_path="video_state",
        )

    @staticmethod
    def _validate_video_hashes(
        video_file: _VideoFilePayload,
        *,
        resource_hash: object,
        transfer_mode: str,
    ) -> None:
        raw_video_hash = video_file["raw_video_hash"].strip()
        if not raw_video_hash:
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        "resource_rows.video_file.raw_video_hash is required"
                    )
                }
            )
        if raw_video_hash != resource_hash:
            raise serializers.ValidationError(
                {
                    "resource_hash": (
                        "resource_hash must match resource_rows.video_file.raw_video_hash"
                    )
                }
            )
        if (
            transfer_mode == TransferJob.TransferMode.METADATA_AND_PROCESSED_MEDIA.value
            and not video_file.get("processed_video_hash", "").strip()
        ):
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        "resource_rows.video_file.processed_video_hash is "
                        "required when processed video media will be uploaded"
                    )
                }
            )

    def _validate_report_resource(
        self,
        resource_rows: dict[str, object],
        *,
        resource_hash: object,
        transfer_mode: str,
    ) -> None:
        report_file = cast(_ReportFilePayload | None, resource_rows.get("raw_pdf_file"))
        if report_file is None:
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        "resource_rows.raw_pdf_file is required for report transfers"
                    )
                }
            )
        self._validate_report_hash(report_file, resource_hash=resource_hash)
        report_state_payload = cast(
            dict[str, object], resource_rows.get("raw_pdf_state", {})
        )
        anonymization_status = self._resolve_report_anonymization_status(
            report_state_payload
        )
        self._validate_transfer_eligible_anonymization_status(
            anonymization_status=anonymization_status,
            resource_kind="report",
            state_payload=report_state_payload,
        )
        self._validate_processed_state_hash(
            report_state_payload,
            transfer_mode=transfer_mode,
            state_path="raw_pdf_state",
        )

    @staticmethod
    def _validate_report_hash(
        report_file: _ReportFilePayload,
        *,
        resource_hash: object,
    ) -> None:
        pdf_hash = report_file["pdf_hash"].strip()
        if not pdf_hash:
            raise serializers.ValidationError(
                {"resource_rows": ("resource_rows.raw_pdf_file.pdf_hash is required")}
            )
        if pdf_hash != resource_hash:
            raise serializers.ValidationError(
                {
                    "resource_hash": (
                        "resource_hash must match resource_rows.raw_pdf_file.pdf_hash"
                    )
                }
            )

    @staticmethod
    def _validate_processed_state_hash(
        state_payload: dict[str, object],
        *,
        transfer_mode: str,
        state_path: str,
    ) -> None:
        if (
            transfer_mode == TransferJob.TransferMode.METADATA_AND_PROCESSED_MEDIA.value
            and not str(state_payload.get("processed_file_sha256", "") or "").strip()
        ):
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        f"resource_rows.{state_path}.processed_file_sha256 is "
                        "required for processed-media transfer"
                    )
                }
            )

    @staticmethod
    def _validate_video_segment_source_scope(
        resource_rows: dict[str, object],
        *,
        source_node_key: str,
    ) -> None:
        segments_value = resource_rows.get("video_segments", [])
        if not isinstance(segments_value, list):
            return
        segments = cast(list[object], segments_value)
        for segment_value in segments:
            if not isinstance(segment_value, dict):
                continue
            segment = cast(dict[str, object], segment_value)
            if str(segment.get("source_node_key") or "") != source_node_key:
                raise serializers.ValidationError(
                    {
                        "resource_rows": (
                            "video segment source_node_key must match transfer "
                            "source_node_key"
                        )
                    }
                )

    def _validate_transfer_eligible_anonymization_status(
        self,
        *,
        anonymization_status: AnonymizationState,
        resource_kind: str,
        state_payload: dict[str, object],
    ) -> None:
        if anonymization_status not in self._TRANSFER_ELIGIBLE_ANONYMIZATION_STATES:
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        f"{resource_kind} transfer is only allowed for anonymized "
                        "data that was explicitly validated. "
                        f"Current anonymization_status={anonymization_status.value!r} is not eligible."
                    )
                }
            )

        required_fields = [
            "anonymized",
            "sensitive_meta_processed",
            "anonymization_validated",
        ]
        if resource_kind == "video":
            required_fields.append("outside_segments_removed")
        if any(state_payload.get(field) is not True for field in required_fields):
            raise serializers.ValidationError(
                {
                    "resource_rows": f"{resource_kind} transfer requires completed and validated anonymization stages: {', '.join(required_fields)}"
                }
            )

    @staticmethod
    def _resolve_video_anonymization_status(
        video_state_payload: dict[str, object],
    ) -> AnonymizationState:
        return derive_video_anonymization_state(
            processing_error=bool(video_state_payload.get("processing_error")),
            anonymization_validated=bool(
                video_state_payload.get("anonymization_validated")
            ),
            sensitive_meta_processed=bool(
                video_state_payload.get("sensitive_meta_processed")
            ),
            frames_extracted=bool(video_state_payload.get("frames_extracted")),
            anonymized=bool(video_state_payload.get("anonymized")),
            was_created=bool(video_state_payload.get("was_created")),
            processing_started=bool(video_state_payload.get("processing_started")),
        )

    @staticmethod
    def _resolve_report_anonymization_status(
        report_state_payload: dict[str, object],
    ) -> AnonymizationState:
        return derive_report_anonymization_state(
            processing_error=bool(report_state_payload.get("processing_error")),
            anonymization_validated=bool(
                report_state_payload.get("anonymization_validated")
            ),
            sensitive_meta_processed=bool(
                report_state_payload.get("sensitive_meta_processed")
            ),
            anonymized=bool(report_state_payload.get("anonymized")),
            processing_started=bool(report_state_payload.get("processing_started")),
        )

    def _validate_sensitive_meta_linkage(
        self, resource_rows: dict[str, object]
    ) -> None:
        sensitive_meta = cast(
            _SensitiveMetaPayload | None, resource_rows.get("sensitive_meta")
        )
        if sensitive_meta is None or not sensitive_meta:
            return

        # Shared resource-row validation already enforces patient and examination UUIDs.
        if not sensitive_meta.get("patient_uuid") or not sensitive_meta.get(
            "examination_uuid"
        ):
            raise serializers.ValidationError(
                "Source patient and examination UUIDs are required"
            )

    def _validate_privacy_boundary(self, resource_rows: dict[str, object]) -> None:
        sensitive_meta = resource_rows.get("sensitive_meta")
        if isinstance(sensitive_meta, dict):
            sensitive_meta_fields = cast(dict[str, object], sensitive_meta)
            direct_identity_fields = sorted(
                set(sensitive_meta_fields).difference(
                    {"patient_uuid", "examination_uuid"}
                )
            )
            if direct_identity_fields:
                raise serializers.ValidationError(
                    {
                        "resource_rows": (
                            "Direct identity fields are prohibited in hub transfers: "
                            + ", ".join(direct_identity_fields)
                        )
                    }
                )

        raw_pdf_file = resource_rows.get("raw_pdf_file")
        if isinstance(raw_pdf_file, dict) and "text" in raw_pdf_file:
            raise serializers.ValidationError(
                {
                    "resource_rows": (
                        "Raw report text is prohibited in hub transfers; use only "
                        "validated anonymized_text."
                    )
                }
            )


class TransferJobStatusSerializer(serializers.ModelSerializer[TransferJob]):
    source_node_key = serializers.CharField(
        source="source_node.node_key", read_only=True
    )
    target_node_key = serializers.CharField(
        source="target_node.node_key", read_only=True
    )
    source_center_key = serializers.CharField(
        source="source_center.center_key",
        read_only=True,
        allow_null=True,
    )
    processed_media_hash = serializers.SerializerMethodField()

    def get_processed_media_hash(self, transfer_job: TransferJob) -> str:
        resource_rows = cast(dict[str, object], transfer_job.resource_rows or {})
        if transfer_job.resource_kind == TransferJob.ResourceKind.VIDEO:
            video_file = cast(dict[str, object], resource_rows.get("video_file") or {})
            return str(video_file.get("processed_video_hash") or "").strip()

        raw_pdf_state = cast(
            dict[str, object], resource_rows.get("raw_pdf_state") or {}
        )
        return str(raw_pdf_state.get("processed_file_sha256") or "").strip()

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]
        model = TransferJob
        fields = [
            "id",
            "transfer_key",
            "source_node_key",
            "target_node_key",
            "source_center_key",
            "resource_kind",
            "resource_hash",
            "processed_media_hash",
            "transfer_mode",
            "transfer_status",
            "processing_policy",
            "processing_intent",
            "processing_decision",
            "cleanup_policy",
            "cleanup_status",
            "payload_schema_version",
            "status_detail",
            "target_object_id",
            "linked_patient_id",
            "linked_patient_examination_id",
            "case_resolution_status",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields
