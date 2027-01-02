from __future__ import annotations

import heapq
import json
import logging
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import chain
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast

from django.db import transaction
from django.db.models import Q, QuerySet
from lx_dtypes.models.contracts import (
    export_config,
    export_result,
)
from lx_dtypes.models.contracts.json_types import JsonScalar
from lx_dtypes.models.contracts.video_frame_export import (
    VideoFrameAnnotationExportProfile,
)

from endoreg_db.helpers.data_load_orchestrator import load_base_db_data
from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.label.annotation.image_classification import (
    ImageClassificationAnnotation,
)
from endoreg_db.models.label.label_video_segment.label_video_segment import (
    LabelVideoSegment,
)
from endoreg_db.models.media.frame.frame import Frame
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.frame_annotation_export import (
    FRAME_ANNOTATION_EXPORT_MANIFEST_NAME,
    FrameAnnotationExportManifest,
    FrameAnnotationExportSegment,
    FrameAnnotationExportVideo,
    RecordingTimestampIdentity,
)
from endoreg_db.schemas.persisted_json import VideoFileMetaPayload
from endoreg_db.schemas.video_storage import VideoSourceTimelineEvidence
from endoreg_db.services.hub.deployment import local_study_server_mode_enabled
from endoreg_db.services.media.csv_export import csv_lines
from endoreg_db.services.media.export_file_names import (
    resolve_export_file_name,
)
from endoreg_db.services.media.export_policy import (
    assert_video_media_export_ready,
    validated_export_video_filter,
)
from endoreg_db.services.media.operation_gate import create_video_stream_lease
from endoreg_db.services.streaming.seekable_media_input import (
    SeekableFieldFile,
    serve_seekable_media_input,
)
from endoreg_db.services.video_files._time import video_source_timeline
from endoreg_db.services.video_files.frame_coordinates import (
    artifact_frame_timeline,
    validate_frame_timeline_coordinate,
)
from endoreg_db.services.video_files.io import get_video_frame_dir_path
from endoreg_db.services.video_files.segment_coordinates import (
    SegmentCoordinateError,
    bundle_frame_ancestry,
)
from endoreg_db.services.video_storage.frame_provenance import (
    VideoProvenanceBundle,
    presentation_timestamp_identity,
    resolve_video_provenance,
)
from endoreg_db.utils.encryption.storage_materialization import (
    materialized_plaintext_field_file,
)
from endoreg_db.utils.ffmpeg_wrapper import extract_frames as ffmpeg_extract_frames
from endoreg_db.utils.ffmpeg_wrapper import (
    extract_frames_by_presentation_timestamp as ffmpeg_extract_frames_by_pts,
)
from endoreg_db.utils.ffmpeg_wrapper import (
    extract_selected_frames as ffmpeg_extract_selected_frames,
)
from endoreg_db.utils.ffmpeg_wrapper import (
    extract_selected_frames_streamed as ffmpeg_extract_selected_frames_streamed,
)
from endoreg_db.utils.file_operations import (
    atomic_copy_file,
    atomic_move_file,
    atomic_write_file,
    ensure_directory,
    safe_rmtree,
    safe_unlink_file,
)
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.paths import (
    ensure_within_protected_media_root,
    normalize_protected_media_relative_path,
    resolve_existing_protected_media_path,
)
from endoreg_db.utils.storage import ensure_local_file
from endoreg_db.utils.storage_streaming import (
    field_file_has_decrypted_range_storage,
    local_plaintext_path_from_name,
    maybe_local_plaintext_path,
)
from endoreg_db.utils.structured_logging import emit_structured_event
from endoreg_db.utils.video.timeline import (
    validate_presentation_timestamp_seconds,
    validate_stream_time_base,
)

logger = logging.getLogger(__name__)

type AnnotationFieldName = Literal[
    "annotation_id",
    "video_id",
    "raw_video_hash",
    "frame_id",
    "frame_number",
    "frame_relative_path",
    "frame_timestamp",
    "presentation_timestamp",
    "presentation_time_seconds",
    "stream_time_base_num",
    "stream_time_base_den",
    "timeline_version",
    "export_frame_index",
    "artifact_kind",
    "artifact_sha256",
    "label_id",
    "label_name",
    "value",
    "float_value",
    "annotator",
    "information_source_id",
    "information_source_name",
    "model_meta_id",
    "date_created",
    "date_modified",
]

DEFAULT_FIELDNAMES: tuple[AnnotationFieldName, ...] = (
    "annotation_id",
    "video_id",
    "raw_video_hash",
    "frame_id",
    "frame_number",
    "frame_relative_path",
    "frame_timestamp",
    "presentation_timestamp",
    "presentation_time_seconds",
    "stream_time_base_num",
    "stream_time_base_den",
    "timeline_version",
    "export_frame_index",
    "artifact_kind",
    "artifact_sha256",
    "label_id",
    "label_name",
    "value",
    "float_value",
    "annotator",
    "information_source_id",
    "information_source_name",
    "model_meta_id",
    "date_created",
    "date_modified",
)


class AnnotationRow(TypedDict):
    annotation_id: int
    video_id: int | None
    raw_video_hash: str | None
    frame_id: int | None
    frame_number: int | None
    frame_relative_path: str | None
    frame_timestamp: float | None
    presentation_timestamp: int | None
    presentation_time_seconds: float | None
    stream_time_base_num: int | None
    stream_time_base_den: int | None
    timeline_version: str | None
    export_frame_index: int
    artifact_kind: str
    artifact_sha256: str | None
    label_name: str | None
    label_id: int | None
    value: bool | None
    float_value: float | None
    annotator: str | None
    information_source_id: int | None
    information_source_name: str | None
    model_meta_id: int | None
    date_created: str | None
    date_modified: str | None


class _LabelExportModel(Protocol):
    pk: int
    name: str


class _InformationSourceExportModel(Protocol):
    pk: int
    name: str


class _ModelMetaExportModel(Protocol):
    pk: int


class _FrameExportModel(Protocol):
    pk: int
    frame_number: int
    relative_path: str
    timestamp: float | None
    presentation_timestamp: int | None
    file_path: str
    video: VideoFile


class _FrameQuerySetLike(Protocol):
    def only(self, *fields: str) -> Iterable[_FrameExportModel]: ...


class _VideoFramesExportModel(Protocol):
    pk: int
    frames: _FrameQuerySetLike


class _VideoHashExportModel(Protocol):
    pk: int
    raw_video_hash: str | None
    processed_video_hash: str | None
    meta: dict[str, object] | None
    state: object | None


class _AnnotationExportModel(Protocol):
    pk: int
    frame: _FrameExportModel
    label: _LabelExportModel
    value: bool | None
    float_value: float | None
    annotator: str | None
    information_source: _InformationSourceExportModel | None
    model_meta: _ModelMetaExportModel | None
    date_created: datetime | None
    date_modified: datetime | None


class _LabelVideoSegmentExportModel(Protocol):
    pk: int
    label: _LabelExportModel | None
    video_file: VideoFile
    start_frame_number: int
    end_frame_number: int
    source_id: int | None

    def get_model_meta(self) -> _ModelMetaExportModel | None: ...


class _FrameValueRow(TypedDict):
    frame__video_id: int | None
    frame_id: int | None


class _SegmentBoundaryFrameRow(TypedDict):
    video_id: int
    frame_number: int
    presentation_timestamp: int | None
    timestamp: float | None


@dataclass(frozen=True)
class _RequestedFrameCoordinates:
    requested_frame_pks: set[int]
    requested_frame_numbers: list[int]
    frames_by_presentation_timestamp: list[tuple[int, int]] | None
    extract_all_frames: bool
    persisted_coordinates: dict[int, tuple[int, int | None, float | None]]


DEFAULT_TRANSCODE_FPS = 50.0
DEFAULT_TRANSCODE_QUALITY = 2
DEFAULT_TRANSCODE_EXT = "jpg"


def _config_bool(value: (JsonScalar | None), *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def _config_optional_bool(value: (JsonScalar | None)) -> bool | None:
    if value is None:
        return None
    return _config_bool(value)


def _resolve_processed_video_source_path(video: VideoFile) -> Path | None:
    """
    Prefer the central protected-media path resolution used by streaming.
    Fall back to storage-backed downloads (ensure_local_file) elsewhere.
    """
    try:
        field_file = video.processed_file
    except Exception:
        return None

    name = getattr(field_file, "name", None)
    if not name:
        return None

    local_path = maybe_local_plaintext_path(field_file)
    if local_path is not None:
        return local_path
    return local_plaintext_path_from_name(
        name,
        resolver=resolve_existing_protected_media_path,
        # The real resolver enforces the protected-media boundary.
        require_protected_root=False,
    )


class ExportJobFailedError(RuntimeError):
    def __init__(self, message: str, *, original_error: Exception | None = None):
        super().__init__(message)
        self.original_error = original_error


def _normalize_export_config(config: export_config) -> export_config:
    load_base_data = _config_bool(config.load_base_data)
    export_videos = _config_bool(config.export_videos)
    export_frames = _config_bool(config.export_frames, default=True)
    transcode_frames = _config_bool(config.transcode_frames)
    transcode_overwrite = _config_bool(config.transcode_overwrite)
    use_export_flags = _config_bool(config.use_export_flags, default=True)
    all_centers = _config_bool(config.all_centers)
    only_validated = _config_bool(config.only_validated, default=True)
    only_true = _config_optional_bool(config.only_true)
    center_key = str(config.center_key or "").strip() or None

    if config.export_profile == "pts_dataset_v1" and export_frames:
        # The PTS manifest names the processed artifact explicitly, so its images
        # must be regenerated from that same artifact rather than copied from a
        # legacy frame cache with unknown provenance.
        transcode_frames = True
        transcode_overwrite = True
        use_frame_pk_paths = True
    else:
        use_frame_pk_paths = (
            transcode_frames
            if config.use_frame_pk_paths is None
            else config.use_frame_pk_paths
        )

    if local_study_server_mode_enabled() and export_frames:
        # Local study server frame-image exports are generated from processed media
        # at export time. Reusing older frame files would not prove anonymized source.
        transcode_frames = True
        transcode_overwrite = True
        use_frame_pk_paths = True

    return replace(
        config,
        load_base_data=load_base_data,
        export_videos=export_videos,
        export_frames=export_frames,
        transcode_frames=transcode_frames,
        transcode_overwrite=transcode_overwrite,
        use_export_flags=use_export_flags,
        all_centers=all_centers,
        only_validated=only_validated,
        only_true=only_true,
        center_key=center_key,
        use_frame_pk_paths=use_frame_pk_paths,
    )


class AnnotationExporterClient:
    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self._logger = logger or logging.getLogger(__name__)

    @transaction.atomic
    def run_export(self, config: export_config) -> export_result:
        config = _normalize_export_config(config)
        _validate_export_scope(config)
        output_path = _resolve_output_path(config)
        output_dir = _resolve_output_dir(config, output_path)
        self._logger.info(
            "Starting annotation export to %s (transcode_frames=%s, limit=%s)",
            output_path,
            config.transcode_frames,
            config.limit,
        )
        load_base_data = config.load_base_data
        if load_base_data:
            self._logger.info("Loading base data before export")
            load_base_db_data()
            load_base_data = False
        try:
            selection = _apply_filters(
                _build_annotations_queryset(),
                video_id=config.video_id,
                label_id=config.label_id,
                information_source_name=config.information_source_name,
                only_true=config.only_true,
                use_export_flags=config.use_export_flags,
                segment_ids=config.segment_ids,
                center_key=config.center_key,
                all_centers=config.all_centers,
                only_validated=config.only_validated,
            )
            if config.limit is not None:
                selection = selection[: config.limit]
            annotations = _snapshot_annotations(selection)
            rows = _build_annotation_rows(
                annotations,
                export_profile=config.export_profile,
                use_frame_pk_paths=bool(config.use_frame_pk_paths),
                frame_ext=config.transcode_ext,
            )
            row_count = len(rows)
            exported_path = _write_annotation_rows(
                output_path, rows, output_format=config.output_format
            )
            video_file_names = _unique_export_file_names(
                _annotation_videos(annotations)
            )
            # Validate the manifest before copying media; write it afterwards so
            # video_file_exported states what was copied with a verified hash.
            manifest = (
                _build_export_manifest(
                    annotations,
                    rows,
                    annotation_file=Path(exported_path),
                    config=config,
                    video_file_names=video_file_names,
                )
                if config.export_profile == "pts_dataset_v1"
                else None
            )
            exported_video_ids: set[int] = set()

            exported_video_count = 0
            exported_frame_count = 0
            video_output_dir = None
            frame_output_dir = None

            if config.export_videos or config.export_frames:
                export_result_data = _export_media_assets(
                    annotations,
                    output_dir=output_dir,
                    export_videos=config.export_videos,
                    export_frames=config.export_frames,
                    transcode_frames=config.transcode_frames,
                    transcode_fps=config.transcode_fps,
                    transcode_quality=config.transcode_quality,
                    transcode_ext=config.transcode_ext,
                    transcode_overwrite=config.transcode_overwrite,
                    use_frame_pk_paths=config.use_frame_pk_paths,
                    strict_media_validation=True,
                    video_file_names=video_file_names,
                )
                exported_video_count = export_result_data["exported_video_count"]
                exported_video_ids = set(export_result_data["exported_video_ids"])
                exported_frame_count = export_result_data["exported_frame_count"]
                video_output_dir = export_result_data["video_output_dir"]
                frame_output_dir = export_result_data["frame_output_dir"]

            if manifest is not None:
                write_export_manifest(
                    manifest.with_video_file_exported(
                        {
                            video.video_id: video.video_id in exported_video_ids
                            for video in manifest.videos
                        }
                    ),
                    directory=Path(exported_path).parent,
                )
            self._logger.info(
                "Annotation export completed successfully: %s", exported_path
            )
            return export_result(
                output_path=Path(exported_path),
                row_count=row_count,
                success=True,
                exported_video_count=exported_video_count,
                exported_frame_count=exported_frame_count,
                video_output_dir=video_output_dir,
                frame_output_dir=frame_output_dir,
            )
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            self._logger.error(
                "Annotation export failed for %s: %s",
                output_path,
                exc,
                exc_info=True,
            )
            raise ExportJobFailedError(
                "annotation export failed", original_error=exc
            ) from exc
        except Exception as exc:
            self._logger.exception(
                "Annotation export failed unexpectedly for %s", output_path
            )
            raise ExportJobFailedError(
                "annotation export failed", original_error=exc
            ) from exc
        finally:
            self._logger.info("Annotation export finished for %s", output_path)


@transaction.atomic
def export_frames_with_labels_to_csv(
    output_path: Path | str,
    *,
    export_profile: VideoFrameAnnotationExportProfile = "legacy_table_v1",
    annotations: QuerySet[ImageClassificationAnnotation] | None = None,
    video_id: int | None = None,
    label_id: int | None = None,
    information_source_name: str | None = None,
    only_true: bool | None = None,
    limit: int | None = None,
    load_base_data: bool = False,
    export_videos: bool = False,
    export_frames: bool = True,
    use_export_flags: bool = True,
    segment_ids: list[int] | None = None,
    center_key: str | None = None,
    all_centers: bool = False,
    only_validated: bool = True,
    transcode_frames: bool = False,
    transcode_fps: float = DEFAULT_TRANSCODE_FPS,
    transcode_quality: int = DEFAULT_TRANSCODE_QUALITY,
    transcode_ext: str = DEFAULT_TRANSCODE_EXT,
    transcode_overwrite: bool = False,
    use_frame_pk_paths: bool | None = None,
) -> Path:
    if load_base_data:
        load_base_db_data()

    output_file = Path(output_path)
    validate_annotation_table_destination(output_file)
    ensure_directory(output_file.parent)

    if annotations is None:
        annotations = _build_annotations_queryset()
    annotations = _apply_filters(
        annotations,
        video_id=video_id,
        label_id=label_id,
        information_source_name=information_source_name,
        only_true=only_true,
        use_export_flags=use_export_flags,
        segment_ids=segment_ids,
        center_key=center_key,
        all_centers=all_centers,
        only_validated=only_validated,
    )
    if limit is not None:
        annotations = annotations[:limit]
    selected_annotations = _snapshot_annotations(annotations)

    if use_frame_pk_paths is None:
        use_frame_pk_paths = transcode_frames
    if local_study_server_mode_enabled() and export_frames:
        transcode_frames = True
        transcode_overwrite = True
        use_frame_pk_paths = True

    if transcode_frames:
        transcode_videos_for_annotations(
            selected_annotations,
            fps=transcode_fps,
            quality=transcode_quality,
            ext=transcode_ext,
            overwrite=transcode_overwrite,
            export_frame_root=(
                output_file.parent / "generated_frames"
                if local_study_server_mode_enabled()
                else None
            ),
        )

    rows = _build_annotation_rows(
        selected_annotations,
        export_profile=export_profile,
        use_frame_pk_paths=use_frame_pk_paths,
        frame_ext=transcode_ext,
    )
    return _write_annotation_rows(output_file, rows, output_format="csv")


@transaction.atomic
def export_frames_with_labels_to_json(
    output_path: Path | str,
    *,
    export_profile: VideoFrameAnnotationExportProfile = "legacy_table_v1",
    annotations: QuerySet[ImageClassificationAnnotation] | None = None,
    video_id: int | None = None,
    label_id: int | None = None,
    information_source_name: str | None = None,
    only_true: bool | None = None,
    limit: int | None = None,
    load_base_data: bool = False,
    export_videos: bool = False,
    export_frames: bool = True,
    use_export_flags: bool = True,
    segment_ids: list[int] | None = None,
    center_key: str | None = None,
    all_centers: bool = False,
    only_validated: bool = True,
    transcode_frames: bool = False,
    transcode_fps: float = DEFAULT_TRANSCODE_FPS,
    transcode_quality: int = DEFAULT_TRANSCODE_QUALITY,
    transcode_ext: str = DEFAULT_TRANSCODE_EXT,
    transcode_overwrite: bool = False,
    use_frame_pk_paths: bool | None = None,
) -> Path:
    if load_base_data:
        load_base_db_data()

    output_file = Path(output_path)
    validate_annotation_table_destination(output_file)
    ensure_directory(output_file.parent)

    if annotations is None:
        annotations = _build_annotations_queryset()

    annotations = _apply_filters(
        annotations,
        video_id=video_id,
        label_id=label_id,
        information_source_name=information_source_name,
        only_true=only_true,
        use_export_flags=use_export_flags,
        segment_ids=segment_ids,
        center_key=center_key,
        all_centers=all_centers,
        only_validated=only_validated,
    )

    if limit is not None:
        annotations = annotations[:limit]
    selected_annotations = _snapshot_annotations(annotations)

    if use_frame_pk_paths is None:
        use_frame_pk_paths = transcode_frames
    if local_study_server_mode_enabled() and export_frames:
        transcode_frames = True
        transcode_overwrite = True
        use_frame_pk_paths = True

    if transcode_frames:
        transcode_videos_for_annotations(
            selected_annotations,
            fps=transcode_fps,
            quality=transcode_quality,
            ext=transcode_ext,
            overwrite=transcode_overwrite,
            export_frame_root=(
                output_file.parent / "generated_frames"
                if local_study_server_mode_enabled()
                else None
            ),
        )

    rows = _build_annotation_rows(
        selected_annotations,
        export_profile=export_profile,
        use_frame_pk_paths=use_frame_pk_paths,
        frame_ext=transcode_ext,
    )

    return _write_annotation_rows(output_file, rows, output_format="json")


def _snapshot_annotations(
    selection: QuerySet[ImageClassificationAnnotation],
) -> list[ImageClassificationAnnotation]:
    annotations = list(_with_shared_annotation_videos(selection))
    # Publication and cleanup use these same rows. Keep their locks through
    # table generation and media copying, even when an export outlives a lease.
    previous_videos = {
        annotation.frame.video.pk: annotation.frame.video for annotation in annotations
    }
    videos = {
        video.pk: video
        for video in VideoFile.objects.select_for_update()
        .filter(pk__in=previous_videos)
        .order_by("pk")
    }
    for video in videos.values():
        create_video_stream_lease(video, file_type="processed")
    for previous in previous_videos.values():
        current = videos[previous.pk]
        if (
            previous.processed_video_hash != current.processed_video_hash
            or previous.processed_file.name != current.processed_file.name
            or previous.meta != current.meta
        ):
            raise ValueError("Video generation changed during annotation selection")
    for annotation in annotations:
        annotation.frame.video = videos[annotation.frame.video.pk]
    return annotations


def validate_annotation_table_destination(output_file: Path) -> None:
    """Keep annotation data distinct from its reserved manifest, including aliases."""
    manifest_path = output_file.parent / FRAME_ANNOTATION_EXPORT_MANIFEST_NAME
    if output_file.resolve() == manifest_path.resolve():
        raise ValueError(
            "Annotation table must not overwrite the reserved export manifest."
        )


def _write_annotation_rows(
    output_file: Path, rows: list[AnnotationRow], *, output_format: str
) -> Path:
    validate_annotation_table_destination(output_file)
    ensure_directory(output_file.parent)
    if output_format == "json":
        data = json.dumps(rows, indent=2, ensure_ascii=False).encode("utf-8")
    else:
        csv_rows = ([row[name] for name in DEFAULT_FIELDNAMES] for row in rows)
        data = "".join(csv_lines(chain((DEFAULT_FIELDNAMES,), csv_rows))).encode(
            "utf-8"
        )
    atomic_write_file(destination=output_file, content=[data])
    return output_file


def _resolve_output_path(config: export_config) -> Path:
    output_path = Path(config.output_path)
    output_dir = config.output_dir
    if output_dir:
        base_dir = Path(output_dir)
        if not output_path.is_absolute():
            output_path = base_dir / output_path
    validate_annotation_table_destination(output_path)
    return output_path


def _resolve_output_dir(config: export_config, output_path: Path) -> Path:
    if config.output_dir:
        return Path(config.output_dir)
    return output_path.parent


def _validate_export_scope(config: export_config) -> None:
    normalized_center_key = (config.center_key or "").strip()
    config_center_key = normalized_center_key or None

    if config_center_key and config.all_centers:
        raise ValueError("Export scope must use center_key or all_centers, not both")

    if config_center_key:
        if not Center.objects.filter(center_key=config_center_key).exists():
            raise ValueError(f"Unknown center_key: {config_center_key}")

    if local_study_server_mode_enabled() and not (
        bool(config_center_key) ^ bool(config.all_centers)
    ):
        raise ValueError(
            "local_study_server exports require exactly one center scope: "
            "center_key or all_centers"
        )


class ExportAssetResult(TypedDict):
    exported_video_count: int
    exported_video_ids: list[int]
    exported_frame_count: int
    video_output_dir: Path | None
    frame_output_dir: Path | None


def _export_media_assets(
    annotations: QuerySet[ImageClassificationAnnotation]
    | list[ImageClassificationAnnotation],
    *,
    output_dir: Path,
    export_videos: bool,
    export_frames: bool,
    transcode_frames: bool,
    transcode_fps: float,
    transcode_quality: int,
    transcode_ext: str,
    transcode_overwrite: bool,
    use_frame_pk_paths: bool | None,
    strict_media_validation: bool,
    video_file_names: Mapping[int, str] | None = None,
) -> ExportAssetResult:
    ensure_directory(output_dir)
    video_output_dir = output_dir / "videos" if export_videos else None
    frame_output_dir = output_dir / "frames" if export_frames else None

    if export_videos and video_output_dir:
        ensure_directory(video_output_dir)
    if export_frames and frame_output_dir:
        ensure_directory(frame_output_dir)

    if use_frame_pk_paths is None:
        use_frame_pk_paths = transcode_frames

    exported_video_ids: set[int] = set()
    exported_frame_count = 0
    generated_frame_root = output_dir / "generated_frames" if transcode_frames else None

    if export_videos:
        exported_video_ids = _export_videos_from_annotations(
            annotations,
            output_dir=video_output_dir,
            strict_media_validation=strict_media_validation,
            video_file_names=video_file_names,
        )

    if export_frames:
        if transcode_frames:
            transcode_videos_for_annotations(
                annotations,
                fps=transcode_fps,
                quality=transcode_quality,
                ext=transcode_ext,
                overwrite=transcode_overwrite,
                export_frame_root=generated_frame_root,
            )
        exported_frame_count = _export_frames_from_annotations(
            annotations,
            output_dir=frame_output_dir,
            use_frame_pk_paths=use_frame_pk_paths,
            frame_ext=transcode_ext,
            strict_media_validation=strict_media_validation,
            generated_frame_root=generated_frame_root,
        )

    return {
        "exported_video_count": len(exported_video_ids),
        "exported_video_ids": sorted(exported_video_ids),
        "exported_frame_count": exported_frame_count,
        "video_output_dir": video_output_dir,
        "frame_output_dir": frame_output_dir,
    }


def _annotation_videos(
    annotations: QuerySet[ImageClassificationAnnotation]
    | list[ImageClassificationAnnotation],
) -> list[VideoFile]:
    if isinstance(annotations, list):
        return sorted(
            {item.frame.video.pk: item.frame.video for item in annotations}.values(),
            key=lambda video: int(video.pk),
        )
    video_ids = (
        annotations.values_list("frame__video_id", flat=True)
        .distinct()
        .order_by("frame__video_id")
    )
    return sorted(
        VideoFile.objects.filter(pk__in=video_ids), key=lambda video: int(video.pk)
    )


def _unique_export_file_names(videos: Iterable[VideoFile]) -> dict[int, str]:
    """Identifier-free export names; repeated names gain a video id suffix."""
    names: dict[int, str] = {}
    used: set[str] = set()
    for video in sorted(videos, key=lambda item: int(item.pk)):
        file_name = resolve_export_file_name(video).file_name
        path = Path(file_name)
        collision = 0
        while file_name in used:
            collision += 1
            suffix = f"_video{video.pk}" + (f"_{collision}" if collision > 1 else "")
            file_name = f"{path.stem}{suffix}{path.suffix}"
        used.add(file_name)
        names[int(video.pk)] = file_name
    return names


def _export_videos_from_annotations(
    annotations: QuerySet[ImageClassificationAnnotation]
    | list[ImageClassificationAnnotation],
    *,
    output_dir: Path | None,
    strict_media_validation: bool = True,
    video_file_names: Mapping[int, str] | None = None,
) -> set[int]:
    """Copy each processed master; return the ids whose copy matched its hash."""
    if output_dir is None:
        return set()

    videos = _annotation_videos(annotations)
    file_names = (
        video_file_names
        if video_file_names is not None
        else _unique_export_file_names(videos)
    )
    exported_ids: set[int] = set()

    for video in videos:
        try:
            try:
                assert_video_media_export_ready(video)
            except (ValueError, FileNotFoundError) as exc:
                if strict_media_validation:
                    raise
                logger.warning(str(exc))
                continue

            if copy_verified_processed_video(
                video,
                destination=output_dir / file_names[int(video.pk)],
                strict_media_validation=strict_media_validation,
            ):
                exported_ids.add(int(video.pk))
        except (OSError, ValueError, FileNotFoundError) as exc:
            if strict_media_validation:
                raise
            logger.warning("Skipping video %s: %s", video.pk, exc)

    return exported_ids


def copy_verified_processed_video(
    video: VideoFile,
    *,
    destination: Path,
    strict_media_validation: bool = True,
) -> bool:
    """Copy the processed master and prove the bytes are its recorded artifact.

    A copy whose SHA-256 differs from ``processed_video_hash`` is removed and
    repaired from the next source: the protected media path, then the storage
    backend. If no source yields the recorded bytes the export continues without
    this video, the manifest records ``video_file_exported: false`` and a
    ``export_video_unverified`` warning names the video for integrity repair.
    """
    expected_sha256 = video.processed_video_hash
    if not expected_sha256:
        raise ValueError(f"Video {video.pk} has no processed-artifact identity")

    source_path = _resolve_processed_video_source_path(video)
    if source_path is not None and _copy_and_verify_video(
        video,
        source=source_path,
        destination=destination,
        expected_sha256=expected_sha256,
        source_kind="protected_path",
        strict_media_validation=strict_media_validation,
    ):
        return True

    processed_file = getattr(video, "processed_file", None)
    if processed_file and processed_file.name:
        with ensure_local_file(processed_file) as stored_path:
            if _copy_and_verify_video(
                video,
                source=stored_path,
                destination=destination,
                expected_sha256=expected_sha256,
                source_kind="storage",
                strict_media_validation=strict_media_validation,
            ):
                return True

    emit_structured_event(
        logger,
        "export_video_unverified",
        level=logging.WARNING,
        video_id=int(video.pk),
        expected_sha256=expected_sha256,
        repair_command="reconcile_media_integrity",
    )
    return False


def _copy_and_verify_video(
    video: VideoFile,
    *,
    source: Path,
    destination: Path,
    expected_sha256: str,
    source_kind: Literal["protected_path", "storage"],
    strict_media_validation: bool,
) -> bool:
    try:
        atomic_copy_file(source=source, destination=destination)
    except OSError as exc:
        if strict_media_validation:
            raise
        logger.warning("Failed to export video %s from %s: %s", video.pk, source, exc)
        return False
    actual_sha256 = get_file_hash(destination)
    if actual_sha256 == expected_sha256:
        return True
    safe_unlink_file(destination, missing_ok=True)
    emit_structured_event(
        logger,
        "export_video_hash_mismatch",
        level=logging.WARNING,
        video_id=int(video.pk),
        source_kind=source_kind,
        expected_sha256=expected_sha256,
        actual_sha256=actual_sha256,
    )
    return False


def _require_export_frame_paths(
    generated_frame_root: Path | None, use_frame_pk_paths: bool
) -> None:
    if local_study_server_mode_enabled() and generated_frame_root is None:
        raise ValueError(
            "local_study_server frame media export requires export-scoped "
            "generated frames from processed_file"
        )
    if local_study_server_mode_enabled() and not use_frame_pk_paths:
        raise ValueError(
            "local_study_server frame media export requires frame-pk paths "
            "generated from processed_file"
        )


def _export_frames_from_annotations(
    annotations: QuerySet[ImageClassificationAnnotation]
    | list[ImageClassificationAnnotation],
    *,
    output_dir: Path | None,
    use_frame_pk_paths: bool,
    frame_ext: str,
    strict_media_validation: bool = True,
    generated_frame_root: Path | None = None,
) -> int:
    if output_dir is None:
        return 0
    _require_export_frame_paths(generated_frame_root, use_frame_pk_paths)

    exported_count = 0
    copied_frames: set[tuple[int, str]] = set()

    checked_videos: set[int] = set()
    for annotation in annotations:
        annotation_export = cast(_AnnotationExportModel, annotation)
        frame = annotation_export.frame
        video = frame.video
        try:
            if video.pk not in checked_videos:
                assert_video_media_export_ready(video)
                checked_videos.add(video.pk)
        except (ValueError, FileNotFoundError) as exc:
            if strict_media_validation:
                raise
            logger.warning(str(exc))
            continue

        frame_relative_path = (
            _frame_pk_filename(frame.pk, frame_ext)
            if use_frame_pk_paths
            else frame.relative_path
        )
        if not frame_relative_path:
            if strict_media_validation:
                raise ValueError(f"Export frame {frame.pk} has no relative path")
            continue
        try:
            frame_relative_path = normalize_protected_media_relative_path(
                frame_relative_path
            )
        except ValueError as exc:
            if strict_media_validation:
                raise
            logger.warning(
                "Skipping frame %s with unsafe relative path %r: %s",
                frame.pk,
                frame_relative_path,
                exc,
            )
            continue

        frame_key = (video.pk, frame_relative_path)
        if frame_key in copied_frames:
            continue

        source_path = _resolve_frame_source_path(
            frame,
            frame_relative_path=frame_relative_path,
            use_frame_pk_paths=use_frame_pk_paths,
            frame_ext=frame_ext,
            generated_frame_root=generated_frame_root,
        )
        if source_path is None or not source_path.exists():
            if strict_media_validation:
                raise FileNotFoundError(
                    f"Export source missing for video {video.pk} frame {frame.pk}"
                )
            logger.warning(
                "Frame source missing for video %s frame %s",
                video.pk,
                frame.pk,
            )
            continue

        target_dir = output_dir / f"video_{video.pk}"
        target_path = target_dir / frame_relative_path
        ensure_directory(target_path.parent)
        try:
            atomic_copy_file(source=source_path, destination=target_path)
            exported_count += 1
            copied_frames.add(frame_key)
        except OSError as exc:
            if strict_media_validation:
                raise
            logger.warning(
                "Failed to export frame %s from %s: %s",
                frame.pk,
                source_path,
                exc,
            )

    return exported_count


def _resolve_frame_source_path(
    frame: _FrameExportModel,
    *,
    frame_relative_path: str,
    use_frame_pk_paths: bool,
    frame_ext: str,
    generated_frame_root: Path | None = None,
) -> Path | None:
    video = frame.video

    if use_frame_pk_paths:
        if generated_frame_root is not None:
            generated_path = (
                generated_frame_root / f"video_{video.pk}" / frame_relative_path
            )
            if local_study_server_mode_enabled():
                return generated_path
            if generated_path.exists():
                return generated_path
        frame_dir = get_video_frame_dir_path(video)
        if frame_dir is None:
            return None
        pk_path = frame_dir / frame_relative_path
        resolved_pk_path = resolve_existing_protected_media_path(pk_path)
        if resolved_pk_path is not None:
            return resolved_pk_path

    return resolve_existing_protected_media_path(frame.file_path)


def transcode_videos_for_annotations(
    annotations: QuerySet[ImageClassificationAnnotation]
    | list[ImageClassificationAnnotation],
    *,
    fps: float = DEFAULT_TRANSCODE_FPS,
    quality: int = DEFAULT_TRANSCODE_QUALITY,
    ext: str = DEFAULT_TRANSCODE_EXT,
    overwrite: bool = False,
    export_frame_root: Path | None = None,
) -> None:
    frame_rows: Iterable[_FrameValueRow]
    if isinstance(annotations, list):
        frame_rows = [
            {"frame__video_id": item.frame.video.pk, "frame_id": item.frame.pk}
            for item in annotations
        ]
    else:
        frame_rows = cast(
            Iterable[_FrameValueRow],
            annotations.values("frame__video_id", "frame_id"),
        )
    video_frame_pks: dict[int, set[int]] = {}
    for row in frame_rows:
        video_id = row["frame__video_id"]
        frame_id = row["frame_id"]
        if not video_id or not frame_id:
            continue
        video_frame_pks.setdefault(video_id, set()).add(frame_id)

    if not video_frame_pks:
        return

    overwrite = overwrite or local_study_server_mode_enabled()
    videos = (
        list({item.frame.video.pk: item.frame.video for item in annotations}.values())
        if isinstance(annotations, list)
        else list(VideoFile.objects.filter(pk__in=video_frame_pks.keys()))
    )
    for video in videos:
        _transcode_video_to_frame_dir(
            video,
            frame_pks=video_frame_pks.get(video.pk),
            fps=fps,
            quality=quality,
            ext=ext,
            overwrite=overwrite,
            export_frame_root=export_frame_root,
        )


def _transcode_video_to_frame_dir(
    video: VideoFile,
    *,
    frame_pks: set[int] | None,
    fps: float,
    quality: int,
    ext: str,
    overwrite: bool,
    export_frame_root: Path | None = None,
) -> None:
    if export_frame_root is not None:
        frame_dir = export_frame_root / f"video_{video.pk}"
    else:
        video_frame_dir = get_video_frame_dir_path(video)
        if video_frame_dir is None:
            raise ValueError(f"frame dir not available for video {video.pk}")
        frame_dir = ensure_within_protected_media_root(video_frame_dir)

    ensure_directory(frame_dir)

    if frame_pks and not overwrite:
        expected_names = {_frame_pk_filename(pk, ext) for pk in frame_pks}
        existing_names = {path.name for path in frame_dir.glob(f"frame_*.{ext}")}
        if expected_names.issubset(existing_names):
            logger.info(
                "Skipping transcode for video %s: frames already present.",
                video.pk,
            )
            return

    try:
        assert_video_media_export_ready(video)
        source_path = _resolve_processed_video_source_path(video)
        if source_path is None:
            processed_file = getattr(video, "processed_file", None)
            if not processed_file or not getattr(processed_file, "name", None):
                raise FileNotFoundError(
                    f"processed video artifact missing for {video.pk}"
                )
            # Imported annotations may retain frame indices without exact ticks.
            # Decode those indices from scoped plaintext; the seekable path
            # requires persisted presentation timestamps and must not guess them.
            coordinates = _requested_frame_coordinates(video, frame_pks=frame_pks)
            if (
                field_file_has_decrypted_range_storage(processed_file)
                and coordinates.frames_by_presentation_timestamp is not None
            ):
                with serve_seekable_media_input(
                    cast(SeekableFieldFile, processed_file)
                ) as seekable_source:
                    _extract_and_move_transcoded_frames(
                        video,
                        source_path=seekable_source.url,
                        frame_dir=frame_dir,
                        frame_pks=frame_pks,
                        fps=fps,
                        quality=quality,
                        ext=ext,
                        overwrite=overwrite,
                    )
                return
            with materialized_plaintext_field_file(
                processed_file, suffix=".mp4"
            ) as source_path_fallback:
                _extract_and_move_transcoded_frames(
                    video,
                    source_path=source_path_fallback,
                    frame_dir=frame_dir,
                    frame_pks=frame_pks,
                    fps=fps,
                    quality=quality,
                    ext=ext,
                    overwrite=overwrite,
                )
                return

        _extract_and_move_transcoded_frames(
            video,
            source_path=source_path,
            frame_dir=frame_dir,
            frame_pks=frame_pks,
            fps=fps,
            quality=quality,
            ext=ext,
            overwrite=overwrite,
        )
    except (OSError, ValueError, FileNotFoundError) as exc:
        raise ValueError(f"processed video path missing for {video.pk}: {exc}") from exc


def _extract_and_move_transcoded_frames(
    video: VideoFile,
    *,
    source_path: Path | str,
    frame_dir: Path,
    frame_pks: set[int] | None,
    fps: float,
    quality: int,
    ext: str,
    overwrite: bool,
) -> None:
    if fps > 0:
        logger.info(
            "Ignoring legacy transcode_fps=%s for video %s; annotation frame "
            "identity is preserved using source frame coordinates.",
            fps,
            video.pk,
        )
    tmp_dir = ensure_directory(frame_dir / f"transcode_tmp_{uuid.uuid4().hex}")
    try:
        coordinates = _requested_frame_coordinates(video, frame_pks=frame_pks)
        if not coordinates.requested_frame_numbers:
            return

        moved_frame_pks = _extract_requested_frames(
            video,
            source_path=source_path,
            tmp_dir=tmp_dir,
            frame_dir=frame_dir,
            coordinates=coordinates,
            quality=quality,
            ext=ext,
            overwrite=overwrite,
        )
        _require_all_requested_frames(video, coordinates, moved_frame_pks)
    finally:
        safe_rmtree(tmp_dir, missing_ok=True)


def _requested_frame_coordinates(
    video: VideoFile,
    *,
    frame_pks: set[int] | None,
) -> _RequestedFrameCoordinates:
    persisted_coordinates = {
        int(frame.pk): (
            int(frame.frame_number),
            frame.presentation_timestamp,
            frame.timestamp,
        )
        for frame in cast(_VideoFramesExportModel, video).frames.only(
            "pk", "frame_number", "presentation_timestamp", "timestamp"
        )
    }

    all_frame_pks = set(persisted_coordinates)
    requested_frame_pks = all_frame_pks if frame_pks is None else set(frame_pks)

    missing_pks = requested_frame_pks - all_frame_pks
    if missing_pks:
        raise ValueError(
            f"Requested annotation frames are missing for video {video.pk}: "
            f"{sorted(missing_pks)[:10]}"
        )

    requested_frame_numbers = sorted(
        persisted_coordinates[frame_pk][0] for frame_pk in requested_frame_pks
    )

    frames_by_presentation_timestamp = _ordered_presentation_timestamps(
        video,
        frame_pks=frame_pks,
        requested_frame_pks=requested_frame_pks,
        persisted_coordinates=persisted_coordinates,
    )

    return _RequestedFrameCoordinates(
        requested_frame_pks=requested_frame_pks,
        requested_frame_numbers=requested_frame_numbers,
        frames_by_presentation_timestamp=frames_by_presentation_timestamp,
        extract_all_frames=frame_pks is None,
        persisted_coordinates=persisted_coordinates,
    )


def _ordered_presentation_timestamps(
    video: VideoFile,
    *,
    frame_pks: set[int] | None,
    requested_frame_pks: set[int],
    persisted_coordinates: dict[int, tuple[int, int | None, float | None]],
) -> list[tuple[int, int]] | None:
    if frame_pks is None:
        return None

    timestamps = [
        persisted_coordinates[frame_pk][1] for frame_pk in requested_frame_pks
    ]

    if any(timestamp is None for timestamp in timestamps):
        return None

    ordered = sorted(
        (cast(int, persisted_coordinates[frame_pk][1]), frame_pk)
        for frame_pk in requested_frame_pks
    )

    if len({timestamp for timestamp, _ in ordered}) != len(ordered):
        raise ValueError(f"Duplicate presentation timestamps for video {video.pk}")

    return ordered


def _extract_requested_frames(
    video: VideoFile,
    *,
    source_path: Path | str,
    tmp_dir: Path,
    frame_dir: Path,
    coordinates: _RequestedFrameCoordinates,
    quality: int,
    ext: str,
    overwrite: bool,
) -> set[int]:
    # Prototype path: when persisted presentation timestamps are available,
    # preserve frame identity using exact PTS coordinates.
    if coordinates.frames_by_presentation_timestamp is not None:
        return _extract_sparse_presentation_timestamp_frames(
            video,
            source_path=source_path,
            tmp_dir=tmp_dir,
            frame_dir=frame_dir,
            frames_by_presentation_timestamp=(
                coordinates.frames_by_presentation_timestamp
            ),
            persisted_coordinates=coordinates.persisted_coordinates,
            quality=quality,
            ext=ext,
            overwrite=overwrite,
        )

    # The prototype deliberately does not attempt frame-number seeking against
    # an encrypted/non-seekable source when exact PTS coordinates are absent.
    if isinstance(source_path, str):
        raise ValueError(
            "Seekable encrypted export requires exact presentation timestamps"
        )

    # LX-AI optimization:
    #
    # Use streamed selected-frame extraction only for the local frame-number
    # path. This must NOT replace the prototype PTS path above.
    #
    # When extracting all frames, or when frame numbers are duplicated, use
    # the prototype local extraction path instead.
    if not coordinates.extract_all_frames and coordinates.requested_frame_numbers:
        requested_frames = sorted(
            (
                frame
                for frame in cast(_VideoFramesExportModel, video).frames.only(
                    "pk", "frame_number"
                )
                if frame.pk in coordinates.requested_frame_pks
            ),
            key=lambda frame: (frame.frame_number, frame.pk),
        )

        missing_requested_frames = [
            frame
            for frame in requested_frames
            if overwrite or not (frame_dir / _frame_pk_filename(frame.pk, ext)).exists()
        ]

        if not missing_requested_frames:
            return set(coordinates.requested_frame_pks)

        frame_numbers = [int(frame.frame_number) for frame in missing_requested_frames]

        duplicate_frame_numbers = len(frame_numbers) != len(set(frame_numbers))

        if not duplicate_frame_numbers:
            try:
                selected_paths = ffmpeg_extract_selected_frames_streamed(
                    source_path,
                    tmp_dir,
                    frame_numbers=frame_numbers,
                    quality=quality,
                    ext=ext,
                    fps=None,
                )

                moved_frame_pks: set[int] = {
                    int(frame.pk)
                    for frame in requested_frames
                    if not overwrite
                    and (frame_dir / _frame_pk_filename(frame.pk, ext)).exists()
                }

                for frame in missing_requested_frames:
                    frame_number = int(frame.frame_number)
                    extracted_path = selected_paths.get(frame_number)

                    if extracted_path is None:
                        raise FileNotFoundError(
                            "Streamed extraction missing expected frame "
                            f"video={video.pk}, frame_pk={frame.pk}, "
                            f"frame_number={frame_number}"
                        )

                    target_path = frame_dir / _frame_pk_filename(frame.pk, ext)

                    if target_path.exists() and not overwrite:
                        safe_unlink_file(
                            extracted_path,
                            missing_ok=True,
                        )
                        moved_frame_pks.add(int(frame.pk))
                        continue

                    atomic_move_file(
                        source=extracted_path,
                        destination=target_path,
                    )
                    moved_frame_pks.add(int(frame.pk))

                return moved_frame_pks

            except (OSError, RuntimeError, ValueError):
                logger.warning(
                    "Streamed selected extraction failed for video %s; "
                    "falling back to prototype local extraction.",
                    video.pk,
                    exc_info=True,
                )

                # The streamed optimization is only an optimization.
                # Prototype extraction remains the correctness fallback.
                #
                # Any temporary files produced by the failed streamed
                # extraction are cleaned below by the caller's tmp_dir
                # cleanup.

    extracted_paths = _extract_local_frame_paths(
        source_path,
        tmp_dir,
        requested_frame_numbers=coordinates.requested_frame_numbers,
        extract_all=coordinates.extract_all_frames,
        quality=quality,
        ext=ext,
    )

    return _move_extracted_frames_to_pk_names(
        video,
        extracted_paths,
        frame_dir,
        frame_pks=coordinates.requested_frame_pks,
        ext=ext,
        overwrite=overwrite,
    )


def _extract_sparse_presentation_timestamp_frames(
    video: VideoFile,
    *,
    source_path: Path | str,
    tmp_dir: Path,
    frame_dir: Path,
    frames_by_presentation_timestamp: list[tuple[int, int]],
    persisted_coordinates: dict[int, tuple[int, int | None, float | None]],
    quality: int,
    ext: str,
    overwrite: bool,
) -> set[int]:
    time_base_num, time_base_den = _required_video_time_base(video)
    timeline = artifact_frame_timeline(
        video,
        file_type="processed",
        source_path=source_path if isinstance(source_path, Path) else None,
    )
    if (time_base_num, time_base_den) != (
        timeline.time_base_num,
        timeline.time_base_den,
    ):
        raise ValueError("Annotation time base differs from the processed generation.")
    for tick, frame_pk in frames_by_presentation_timestamp:
        frame_number, _, seconds = persisted_coordinates[frame_pk]
        if seconds is None:
            raise ValueError(
                f"Frame {frame_pk} has no persisted presentation timestamp"
            )
        validate_frame_timeline_coordinate(timeline, frame_number, tick, seconds)
    extracted_paths = ffmpeg_extract_frames_by_pts(
        source_path,
        tmp_dir,
        [timestamp for timestamp, _ in frames_by_presentation_timestamp],
        time_base_num=time_base_num,
        time_base_den=time_base_den,
        quality=quality,
        ext=ext,
    )

    return _move_sparse_pts_frames_to_pk_names(
        extracted_paths,
        frame_dir,
        ordered_frame_pks=[
            frame_pk for _, frame_pk in frames_by_presentation_timestamp
        ],
        ext=ext,
        overwrite=overwrite,
    )


def _extract_local_frame_paths(
    source_path: Path,
    tmp_dir: Path,
    *,
    requested_frame_numbers: list[int],
    extract_all: bool,
    quality: int,
    ext: str,
) -> list[Path]:
    if extract_all:
        return ffmpeg_extract_frames(
            source_path,
            tmp_dir,
            quality=quality,
            ext=ext,
            fps=None,
        )
    # Encode only the requested decode indices instead of every frame between
    # the first and last request.
    return ffmpeg_extract_selected_frames(
        source_path,
        tmp_dir,
        frame_numbers=requested_frame_numbers,
        quality=quality,
        ext=ext,
    )


def _require_all_requested_frames(
    video: VideoFile,
    coordinates: _RequestedFrameCoordinates,
    moved_frame_pks: set[int],
) -> None:
    missing_outputs = sorted(coordinates.requested_frame_pks - moved_frame_pks)

    if missing_outputs:
        raise RuntimeError(
            "Identity-preserving extraction did not produce requested frames "
            f"for video {video.pk}: {missing_outputs[:10]}"
        )


def _move_sparse_pts_frames_to_pk_names(
    extracted_paths: list[Path],
    frame_dir: Path,
    *,
    ordered_frame_pks: list[int],
    ext: str,
    overwrite: bool,
) -> set[int]:
    if len(extracted_paths) != len(ordered_frame_pks):
        raise RuntimeError("Sparse presentation-timestamp frame count mismatch")

    moved: set[int] = set()

    for extracted_path, frame_pk in zip(
        sorted(extracted_paths),
        ordered_frame_pks,
        strict=True,
    ):
        target_path = frame_dir / _frame_pk_filename(frame_pk, ext)

        if target_path.exists() and not overwrite:
            safe_unlink_file(
                extracted_path,
                missing_ok=True,
            )
        else:
            atomic_move_file(
                source=extracted_path,
                destination=target_path,
            )

        moved.add(frame_pk)

    return moved


def _required_video_time_base(video: VideoFile) -> tuple[int, int]:
    evidence = _video_timeline_evidence(cast(_VideoHashExportModel, video))

    if evidence is None:
        raise ValueError(f"Video {video.pk} has no pts_v1 timeline evidence")

    numerator = evidence.source.timeline.time_base_num
    denominator = evidence.source.timeline.time_base_den

    if numerator is None or denominator is None:
        raise ValueError(f"Video {video.pk} has no stream time base")
    validate_stream_time_base(numerator, denominator)
    return numerator, denominator


def _move_extracted_frames_to_pk_names(
    video: VideoFile,
    extracted_paths: list[Path],
    frame_dir: Path,
    *,
    frame_pks: set[int] | None,
    ext: str,
    overwrite: bool,
) -> set[int]:
    video_export = cast(_VideoFramesExportModel, video)

    frames_by_number = {
        frame.frame_number: frame
        for frame in video_export.frames.only(
            "pk",
            "frame_number",
        )
    }

    if not frames_by_number:
        raise ValueError(f"No persisted frames available for video {video.pk}")

    moved_frame_pks: set[int] = set()

    for extracted_path in sorted(extracted_paths):
        frame_number = _parse_extracted_frame_number(extracted_path)

        if frame_number is None:
            safe_unlink_file(
                extracted_path,
                missing_ok=True,
            )
            continue

        frame = frames_by_number.get(frame_number)

        if frame is None:
            safe_unlink_file(
                extracted_path,
                missing_ok=True,
            )
            continue

        if frame_pks is not None and frame.pk not in frame_pks:
            safe_unlink_file(
                extracted_path,
                missing_ok=True,
            )
            continue

        target_path = frame_dir / _frame_pk_filename(
            frame.pk,
            ext,
        )

        if target_path.exists() and not overwrite:
            safe_unlink_file(
                extracted_path,
                missing_ok=True,
            )
            moved_frame_pks.add(int(frame.pk))
            continue

        atomic_move_file(
            source=extracted_path,
            destination=target_path,
        )
        moved_frame_pks.add(int(frame.pk))

    return moved_frame_pks


def _parse_extracted_frame_number(frame_path: Path) -> int | None:
    try:
        return int(frame_path.stem.split("_")[-1])
    except (ValueError, IndexError):
        return None


def _frame_pk_filename(frame_pk: int, ext: str) -> str:
    return f"frame_{frame_pk}.{ext}"


def _with_shared_annotation_videos(
    queryset: QuerySet[ImageClassificationAnnotation],
) -> QuerySet[ImageClassificationAnnotation]:
    # Joining the video duplicates its complete timeline JSON for every annotation.
    return (
        queryset.select_related(None)
        .select_related("frame", "label", "information_source", "model_meta")
        .prefetch_related("frame__video")
    )


def _build_annotations_queryset() -> QuerySet[ImageClassificationAnnotation]:
    return _with_shared_annotation_videos(
        ImageClassificationAnnotation.objects.all()
    ).order_by("frame__video_id", "frame__frame_number", "label_id", "id")


def video_annotation_download_rows(
    video: VideoFile, *, use_export_flags: bool
) -> list[AnnotationRow]:
    """Reuse the strict presentation-timestamp export without filesystem output."""
    assert_video_media_export_ready(video)
    annotations = _apply_filters(
        _build_annotations_queryset(),
        video_id=int(video.pk),
        label_id=None,
        information_source_name=None,
        only_true=None,
        use_export_flags=use_export_flags,
        center_key=video.center.center_key,
    )
    return _build_annotation_rows(
        annotations,
        export_profile="pts_dataset_v1",
        use_frame_pk_paths=False,
        frame_ext="jpg",
    )


def _apply_filters(
    annotations: QuerySet[ImageClassificationAnnotation],
    *,
    video_id: int | None,
    label_id: int | None,
    information_source_name: str | None,
    only_true: bool | None,
    use_export_flags: bool = False,
    segment_ids: list[int] | None = None,
    center_key: str | None = None,
    all_centers: bool = False,
    only_validated: bool = True,
) -> QuerySet[ImageClassificationAnnotation]:
    normalized_center_key = (center_key or "").strip()
    if normalized_center_key:
        annotations = annotations.filter(
            frame__video__center__center_key=normalized_center_key
        )
    elif not all_centers and local_study_server_mode_enabled():
        raise ValueError(
            "local_study_server exports require center_key unless all_centers is true"
        )
    if video_id is not None:
        annotations = annotations.filter(frame__video_id=video_id)
    if label_id is not None:
        annotations = annotations.filter(label_id=label_id)
    if information_source_name is not None:
        annotations = annotations.filter(
            information_source__name=information_source_name
        )
    if only_true is not None:
        annotations = annotations.filter(value=only_true)
    if only_validated:
        annotations = annotations.filter(
            validated_export_video_filter(
                video_prefix="frame__video",
                require_export_approval=local_study_server_mode_enabled(),
            )
        )
    if use_export_flags or segment_ids:
        annotations = _filter_annotations_by_segments(
            annotations,
            video_id=video_id,
            segment_ids=segment_ids,
            use_export_flags=use_export_flags,
        )
    return annotations


def _selected_segments(
    *,
    video_ids: Collection[int] | None,
    segment_ids: list[int] | None,
    use_export_flags: bool,
) -> list[LabelVideoSegment]:
    """Segments chosen by explicit ids, export flags, or all of the given videos."""
    segments = LabelVideoSegment.objects.select_related(
        "label", "source", "prediction_meta"
    ).prefetch_related("video_file")
    if video_ids is not None:
        segments = segments.filter(video_file_id__in=video_ids)

    if segment_ids:
        segments = segments.filter(pk__in=segment_ids)
    elif use_export_flags:
        segments = segments.filter(
            Q(export_segment=True) | Q(video_file__export_segments_by_video=True)
        )

    return list(segments.order_by("video_file_id", "start_frame_number", "pk"))


def _filter_annotations_by_segments(
    annotations: QuerySet[ImageClassificationAnnotation],
    *,
    video_id: int | None,
    segment_ids: list[int] | None,
    use_export_flags: bool,
) -> QuerySet[ImageClassificationAnnotation]:
    segment_list = _selected_segments(
        video_ids=None if video_id is None else {video_id},
        segment_ids=segment_ids,
        use_export_flags=use_export_flags,
    )
    if not segment_list:
        return annotations.none()

    segment_filter = Q()
    for segment_row in segment_list:
        segment = cast(_LabelVideoSegmentExportModel, segment_row)
        if segment.label is None:
            continue

        seg_filter = Q(
            frame__video=segment.video_file,
            frame__frame_number__gte=segment.start_frame_number,
            frame__frame_number__lt=segment.end_frame_number,
            label=segment.label,
        )

        if segment.source_id is None:
            seg_filter &= Q(information_source__isnull=True)
        else:
            seg_filter &= Q(information_source_id=segment.source_id)

        model_meta = segment.get_model_meta()
        if model_meta is None:
            seg_filter &= Q(model_meta__isnull=True)
        else:
            seg_filter &= Q(model_meta_id=model_meta.pk)

        segment_filter |= seg_filter

    if not segment_filter:
        return annotations.none()

    return annotations.filter(segment_filter)


def _annotation_to_row(
    annotation: ImageClassificationAnnotation,
    *,
    use_frame_pk_paths: bool,
    frame_ext: str,
    export_frame_index: int,
    timeline: VideoSourceTimelineEvidence | None,
    export_profile: VideoFrameAnnotationExportProfile,
) -> AnnotationRow:
    annotation_export = cast(_AnnotationExportModel, annotation)
    frame = annotation_export.frame
    video = cast(_VideoHashExportModel, frame.video)
    label = annotation_export.label
    information_source = annotation_export.information_source

    if information_source is None:
        raise ValueError("Information Source is None.")

    if use_frame_pk_paths:
        frame_relative_path = _frame_pk_filename(frame.pk, frame_ext)
    else:
        frame_relative_path = frame.relative_path

    model_meta = annotation_export.model_meta
    date_created = annotation_export.date_created
    date_modified = annotation_export.date_modified
    presentation_timestamp = frame.presentation_timestamp
    presentation_time_seconds = frame.timestamp
    time_base_num = (
        timeline.source.timeline.time_base_num if timeline is not None else None
    )
    time_base_den = (
        timeline.source.timeline.time_base_den if timeline is not None else None
    )
    artifact_sha256 = video.processed_video_hash or None
    if export_profile == "pts_dataset_v1":
        if (
            presentation_timestamp is None
            or presentation_time_seconds is None
            or time_base_num is None
            or time_base_den is None
            or artifact_sha256 is None
        ):
            raise ValueError(
                f"Frame {frame.pk} has no complete pts_v1 timeline and processed-artifact identity"
            )
        validate_presentation_timestamp_seconds(
            presentation_timestamp,
            time_base_num,
            time_base_den,
            presentation_time_seconds,
        )

    return {
        "annotation_id": annotation_export.pk,
        "video_id": video.pk,
        "raw_video_hash": video.raw_video_hash,
        "frame_id": frame.pk,
        "frame_number": frame.frame_number,
        "frame_relative_path": frame_relative_path,
        "frame_timestamp": frame.timestamp,
        "presentation_timestamp": presentation_timestamp,
        "presentation_time_seconds": presentation_time_seconds,
        "stream_time_base_num": time_base_num,
        "stream_time_base_den": time_base_den,
        "timeline_version": timeline.timeline_version if timeline is not None else None,
        "export_frame_index": export_frame_index,
        "artifact_kind": "processed",
        "artifact_sha256": artifact_sha256,
        "label_id": label.pk,
        "label_name": label.name,
        "value": annotation_export.value,
        "float_value": annotation_export.float_value,
        "annotator": annotation_export.annotator,
        "information_source_id": information_source.pk,
        "information_source_name": information_source.name,
        "model_meta_id": model_meta.pk if model_meta is not None else None,
        "date_created": date_created.isoformat() if date_created is not None else None,
        "date_modified": date_modified.isoformat()
        if date_modified is not None
        else None,
    }


def _video_timeline_evidence(
    video: _VideoHashExportModel,
) -> VideoSourceTimelineEvidence | None:
    return video_source_timeline(cast(VideoFile, video))


def _build_annotation_rows(
    annotations: QuerySet[ImageClassificationAnnotation]
    | list[ImageClassificationAnnotation],
    *,
    export_profile: VideoFrameAnnotationExportProfile,
    use_frame_pk_paths: bool,
    frame_ext: str,
) -> list[AnnotationRow]:
    # Materialize once with shared parent prefetches, including read-only downloads.
    annotation_rows = list(annotations)
    annotation_rows.sort(key=_annotation_export_sort_key)
    frame_indices: dict[tuple[int, int], int] = {}
    next_index_by_video: dict[int, int] = {}
    rows: list[AnnotationRow] = []
    checked_videos: set[int] = set()
    timelines: dict[int, VideoSourceTimelineEvidence | None] = {}
    for annotation in annotation_rows:
        annotation_export = cast(_AnnotationExportModel, annotation)
        frame = annotation_export.frame
        video_id = int(frame.video.pk)
        if export_profile == "pts_dataset_v1" and video_id not in checked_videos:
            assert_video_media_export_ready(frame.video, verify_content=False)
            checked_videos.add(video_id)
        if video_id not in timelines:
            timelines[video_id] = _video_timeline_evidence(
                cast(_VideoHashExportModel, frame.video)
            )
        frame_key = (video_id, int(frame.pk))
        export_frame_index = frame_indices.get(frame_key)
        if export_frame_index is None:
            export_frame_index = next_index_by_video.get(video_id, 0) + 1
            next_index_by_video[video_id] = export_frame_index
            frame_indices[frame_key] = export_frame_index
        rows.append(
            _annotation_to_row(
                annotation,
                use_frame_pk_paths=use_frame_pk_paths,
                frame_ext=frame_ext,
                export_frame_index=export_frame_index,
                timeline=timelines[video_id],
                export_profile=export_profile,
            )
        )
    return rows


def _annotation_export_sort_key(
    annotation: ImageClassificationAnnotation,
) -> tuple[int, int, int, int, int]:
    annotation_export = cast(_AnnotationExportModel, annotation)
    frame = annotation_export.frame
    timestamp_order = (
        frame.presentation_timestamp
        if frame.presentation_timestamp is not None
        else frame.frame_number
    )
    return (
        int(frame.video.pk),
        int(timestamp_order),
        int(frame.frame_number),
        int(annotation_export.label.pk),
        int(annotation_export.pk),
    )


def _segment_boundary_frames(
    segments: list[_LabelVideoSegmentExportModel],
) -> dict[tuple[int, int], _SegmentBoundaryFrameRow]:
    """Persisted first and last included frame of every segment."""
    wanted: dict[int, set[int]] = {}
    for segment in segments:
        wanted.setdefault(int(segment.video_file.pk), set()).update(
            {segment.start_frame_number, segment.end_frame_number - 1}
        )
    boundaries: dict[tuple[int, int], _SegmentBoundaryFrameRow] = {}
    for video_id, frame_numbers in wanted.items():
        rows = cast(
            Iterable[_SegmentBoundaryFrameRow],
            Frame.objects.filter(
                video_id=video_id, frame_number__in=frame_numbers
            ).values("video_id", "frame_number", "presentation_timestamp", "timestamp"),
        )
        for row in rows:
            boundaries[(video_id, row["frame_number"])] = row
    return boundaries


def _segment_boundary(
    boundaries: dict[tuple[int, int], _SegmentBoundaryFrameRow],
    *,
    segment_id: int,
    video_id: int,
    frame_number: int,
) -> tuple[int, float]:
    row = boundaries.get((video_id, frame_number))
    if row is None or row["presentation_timestamp"] is None or row["timestamp"] is None:
        raise ValueError(
            f"Segment {segment_id} boundary frame {frame_number} has no persisted "
            "presentation timestamp"
        )
    return row["presentation_timestamp"], row["timestamp"]


def _manifest_segments(
    segments: list[_LabelVideoSegmentExportModel],
) -> list[FrameAnnotationExportSegment]:
    boundaries = _segment_boundary_frames(segments)
    entries: list[FrameAnnotationExportSegment] = []
    for segment in segments:
        label = segment.label
        if label is None:
            continue
        video = segment.video_file
        video_id = int(video.pk)
        time_base_num, time_base_den = _required_video_time_base(video)
        start_pts, start_seconds = _segment_boundary(
            boundaries,
            segment_id=segment.pk,
            video_id=video_id,
            frame_number=segment.start_frame_number,
        )
        end_pts, end_seconds = _segment_boundary(
            boundaries,
            segment_id=segment.pk,
            video_id=video_id,
            frame_number=segment.end_frame_number - 1,
        )
        validate_presentation_timestamp_seconds(
            start_pts, time_base_num, time_base_den, start_seconds
        )
        validate_presentation_timestamp_seconds(
            end_pts, time_base_num, time_base_den, end_seconds
        )
        entries.append(
            FrameAnnotationExportSegment(
                segment_id=segment.pk,
                video_id=video_id,
                label_id=label.pk,
                label_name=label.name,
                information_source_id=segment.source_id,
                start_frame_number=segment.start_frame_number,
                end_frame_number=segment.end_frame_number - 1,
                start_presentation_timestamp=start_pts,
                end_presentation_timestamp=end_pts,
                start_presentation_time_seconds=start_seconds,
                end_presentation_time_seconds=end_seconds,
                stream_time_base_num=time_base_num,
                stream_time_base_den=time_base_den,
            )
        )
    return entries


def _assert_rows_line_up_with_segments(
    rows: list[AnnotationRow],
    segments: list[FrameAnnotationExportSegment],
    *,
    require_segment_membership: bool,
) -> None:
    """Every row inside a segment must lie within its boundary timestamps."""
    # Sweep frames without changing export order. Overlapping segments require
    # the latest start and earliest end timestamp, even for nested intervals.
    pending = sorted(segments, key=lambda s: s.start_frame_number, reverse=True)
    # Each heap entry holds the timestamp limit, last included frame and segment ID.
    bounds: dict[
        tuple[int | None, int | None, int | None],
        tuple[list[tuple[int, int, int]], list[tuple[int, int, int]]],
    ] = {}
    for row in sorted(rows, key=lambda r: r["frame_number"] or 0):
        frame = row["frame_number"]
        if frame is not None:
            while pending and pending[-1].start_frame_number <= frame:
                segment = pending.pop()
                key = (
                    segment.video_id,
                    segment.label_id,
                    segment.information_source_id,
                )
                starts, ends = bounds.setdefault(key, ([], []))
                expiry = (segment.end_frame_number, segment.segment_id)
                heapq.heappush(starts, (-segment.start_presentation_timestamp, *expiry))
                heapq.heappush(ends, (segment.end_presentation_timestamp, *expiry))

            key = (row["video_id"], row["label_id"], row["information_source_id"])
            starts, ends = bounds.get(key, ([], []))
            for heap in (starts, ends):
                while heap and heap[0][1] < frame:
                    heapq.heappop(heap)
            if starts:
                timestamp = row["presentation_timestamp"]
                if timestamp is not None and -starts[0][0] <= timestamp <= ends[0][0]:
                    continue
                failed = (
                    starts if timestamp is None or timestamp < -starts[0][0] else ends
                )
                raise ValueError(
                    f"Annotation {row['annotation_id']} presentation timestamp "
                    f"does not lie within segment {failed[0][2]}"
                )

        if require_segment_membership:
            raise ValueError(
                f"Annotation {row['annotation_id']} is outside every exported segment"
            )


def _recording_timestamp_identity(video: VideoFile) -> RecordingTimestampIdentity:
    """Prove exported ticks against the recording; re-timed media is reported."""
    try:
        provenance = resolve_video_provenance(video)
    except ValueError:
        return "unverified"
    if not isinstance(provenance, VideoProvenanceBundle):
        return "unverified"
    try:
        ancestry = bundle_frame_ancestry(provenance)
    except SegmentCoordinateError:
        return "unverified"
    return presentation_timestamp_identity(
        provenance.transformations[0].source,
        provenance.transformations[-1].output,
        ancestry,
    )


def _manifest_videos(
    videos: list[VideoFile],
    *,
    video_file_names: Mapping[int, str],
) -> list[FrameAnnotationExportVideo]:
    entries: list[FrameAnnotationExportVideo] = []
    for video in videos:
        payload = VideoFileMetaPayload.model_validate(video.meta or {})
        recording_time = payload.recording_time
        recording = (
            recording_time.recording
            if recording_time is not None
            and recording_time.recording_hash == video.raw_video_hash
            else None
        )
        time_base_num, time_base_den = _required_video_time_base(video)
        artifact_sha256 = video.processed_video_hash
        if not artifact_sha256:
            raise ValueError(f"Video {video.pk} has no processed-artifact identity")
        entries.append(
            FrameAnnotationExportVideo(
                video_id=int(video.pk),
                video_file_name=video_file_names[int(video.pk)],
                video_file_name_source=resolve_export_file_name(video).source,
                video_file_exported=False,
                artifact_sha256=artifact_sha256,
                stream_time_base_num=time_base_num,
                stream_time_base_den=time_base_den,
                recording_timestamp_identity=_recording_timestamp_identity(video),
                recording_started_at=(
                    recording.recording_started_at if recording else None
                ),
                recording_ended_at=recording.recording_ended_at if recording else None,
            )
        )
    return entries


def _build_export_manifest(
    annotations: list[ImageClassificationAnnotation],
    rows: list[AnnotationRow],
    *,
    annotation_file: Path,
    config: export_config,
    video_file_names: Mapping[int, str],
) -> FrameAnnotationExportManifest:
    videos = _annotation_videos(annotations)
    segment_filtered = bool(config.segment_ids) or config.use_export_flags
    segments = _manifest_segments(
        cast(
            list[_LabelVideoSegmentExportModel],
            _selected_segments(
                video_ids={int(video.pk) for video in videos},
                segment_ids=config.segment_ids,
                use_export_flags=config.use_export_flags,
            ),
        )
    )
    _assert_rows_line_up_with_segments(
        rows, segments, require_segment_membership=segment_filtered
    )
    return FrameAnnotationExportManifest(
        annotation_file_name=annotation_file.name,
        videos=_manifest_videos(videos, video_file_names=video_file_names),
        segments=segments,
    )


def write_export_manifest(
    manifest: FrameAnnotationExportManifest, *, directory: Path
) -> Path:
    manifest_path = directory / FRAME_ANNOTATION_EXPORT_MANIFEST_NAME
    atomic_write_file(
        destination=manifest_path,
        content=[manifest.model_dump_json(indent=2).encode("utf-8")],
    )
    return manifest_path


"""
csv:
python manage.py export_frame_annot \
  --output-path data/export/frames.csv

  
  json:
  python manage.py export_frame_annot \
  --output-path data/export/frames.json \
  --format json


"""
