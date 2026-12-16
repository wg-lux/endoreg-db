from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
from typing import Any

from django.core.management.base import CommandError, CommandParser
from django.db.models import Case, IntegerField, Q, QuerySet, Value, When

from endoreg_db.config.env import get_protected_media_url, nginx_offload_enabled
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.services.video_files.types import VideoArtifactKind
from endoreg_db.services.streaming.hls_media import (
    coerce_hls_artifact_kind,
    dispatch_video_hls_materialization,
    hls_result_is_ready,
    materialize_video_hls,
)
from endoreg_db.services.jobs.heavy_jobs import (
    HeavyJobKind,
    ensure_secure_transport_for_job_kind,
    queue_for_job_kind,
)
from endoreg_db.services.jobs.error_handling import database_recovery_reason
from endoreg_db.utils import ffmpeg_wrapper
from endoreg_db.utils.encryption.encryption import load_master_key

from ._video_command_base import BaseVideoCommand


_HLS_STATUS_VALUES = VideoHlsArtifact.Status.values
_BOTH_ARTIFACT_KINDS = "both"


@dataclass(frozen=True)
class _PreflightResult:
    master_key_available: bool
    ffmpeg_available: bool
    ffmpeg_executable: str
    nginx_offload_enabled: bool
    nginx_protected_media_url: str
    queue: str
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "master_key_available": self.master_key_available,
            "ffmpeg_available": self.ffmpeg_available,
            "ffmpeg_executable": self.ffmpeg_executable,
            "nginx_offload_enabled": self.nginx_offload_enabled,
            "nginx_protected_media_url": self.nginx_protected_media_url,
            "queue": self.queue,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class _RunOptions:
    limit: int | None
    video_ids: list[int] | None
    artifact_kind: str
    artifact_kinds: tuple[str, ...]
    apply_changes: bool
    inline: bool
    force: bool
    fail_fast: bool
    json_output: bool


class Command(BaseVideoCommand):
    help = (
        "Generate compatible AES-128 encrypted HTTP Live Streaming (HLS) "
        "artifacts. Defaults to dry-run selection; use --apply to dispatch work "
        "to the ffmpeg_media Celery queue. Processed artifacts run before raw "
        "artifacts, with validated or segment-annotated processed videos first."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        self.add_video_selection_arguments(parser)
        parser.add_argument(
            "--artifact-kind",
            default=_BOTH_ARTIFACT_KINDS,
            help=(
                "Video artifact to materialize as encrypted HLS. "
                "Defaults to both required local artifacts; use raw for local "
                "clinical review only or processed for anonymized playback only."
            ),
        )
        self.add_apply_argument(
            parser,
            help_text=(
                "Dispatch or run HLS materialization. Without this flag, dry run."
            ),
        )
        parser.add_argument(
            "--inline",
            action="store_true",
            help="Run materialization synchronously instead of dispatching Celery.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Regenerate HLS artifacts even if a ready artifact exists.",
        )
        parser.add_argument(
            "--fail-fast",
            action="store_true",
            help="Stop after the first inline materialization failure.",
        )
        self.add_json_output_argument(parser)

    def handle(self, *args: object, **options: object) -> None:
        run_options = self._run_options(options)
        selected_videos = list(
            self._queryset(
                artifact_kinds=run_options.artifact_kinds,
                video_ids=run_options.video_ids,
                limit=run_options.limit,
            )
        )
        queue = queue_for_job_kind(HeavyJobKind.VIDEO_HLS_MATERIALIZATION)
        audit = self._selected_audit(run_options)
        preflight = self._preflight(queue=queue)
        self._validate_transport(run_options)
        selected_artifacts = self._selected_artifact_count(
            selected_videos, run_options.artifact_kinds
        )
        self._fail_on_preflight_errors(
            run_options=run_options,
            selected=len(selected_videos),
            selected_artifacts=selected_artifacts,
            audit=audit,
            preflight=preflight,
        )
        results = self._process_videos(
            videos=selected_videos,
            run_options=run_options,
            queue=queue,
        )
        self._write_completion(
            run_options=run_options,
            selected=len(selected_videos),
            selected_artifacts=selected_artifacts,
            audit=audit,
            preflight=preflight,
            results=results,
        )
        self._raise_on_failures(results)

    @staticmethod
    def _artifact_kinds(artifact_kind: str) -> tuple[str, ...]:
        if artifact_kind == _BOTH_ARTIFACT_KINDS:
            return (VideoArtifactKind.PROCESSED.value, VideoArtifactKind.RAW.value)
        try:
            return (coerce_hls_artifact_kind(artifact_kind).value,)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

    def _run_options(self, options: dict[str, object]) -> _RunOptions:
        artifact_kind = (
            str(options.get("artifact_kind") or _BOTH_ARTIFACT_KINDS).strip().lower()
        )
        return _RunOptions(
            limit=self.positive_limit_from_options(options),
            video_ids=self.selected_video_ids_from_options(options),
            artifact_kind=artifact_kind,
            artifact_kinds=self._artifact_kinds(artifact_kind),
            apply_changes=bool(options.get("apply")),
            inline=bool(options.get("inline")),
            force=bool(options.get("force")),
            fail_fast=bool(options.get("fail_fast")),
            json_output=bool(options.get("json_output")),
        )

    def _selected_audit(self, run_options: _RunOptions) -> dict[str, object]:
        if run_options.artifact_kind != _BOTH_ARTIFACT_KINDS:
            return self._audit_summary(
                artifact_kind=run_options.artifact_kinds[0],
                video_ids=run_options.video_ids,
            )
        return {
            artifact_kind: self._audit_summary(
                artifact_kind=artifact_kind,
                video_ids=run_options.video_ids,
            )
            for artifact_kind in run_options.artifact_kinds
        }

    @classmethod
    def _selected_artifact_count(
        cls,
        videos: list[VideoFile],
        artifact_kinds: tuple[str, ...],
    ) -> int:
        return sum(
            cls._video_has_source(video, artifact_kind=artifact_kind)
            for video in videos
            for artifact_kind in artifact_kinds
        )

    @staticmethod
    def _validate_transport(run_options: _RunOptions) -> None:
        if not run_options.apply_changes or run_options.inline:
            return
        try:
            ensure_secure_transport_for_job_kind(HeavyJobKind.VIDEO_HLS_MATERIALIZATION)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc

    def _fail_on_preflight_errors(
        self,
        *,
        run_options: _RunOptions,
        selected: int,
        selected_artifacts: int,
        audit: dict[str, object],
        preflight: _PreflightResult,
    ) -> None:
        if not run_options.apply_changes or not selected or not preflight.errors:
            return
        payload = self._payload(
            apply_changes=run_options.apply_changes,
            inline=run_options.inline,
            artifact_kind=run_options.artifact_kind,
            selected=selected,
            selected_artifacts=selected_artifacts,
            audit=audit,
            preflight=preflight,
            results=[],
        )
        if run_options.json_output:
            self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
        raise CommandError(
            "HLS materialization preflight failed: " + "; ".join(preflight.errors)
        )

    def _process_videos(
        self,
        *,
        videos: list[VideoFile],
        run_options: _RunOptions,
        queue: str,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        reimporting: set[int] = set()
        if run_options.apply_changes:
            from endoreg_db.services.video_storage.generation_cleanup import (
                cleanup_validated_raw_video,
            )

            for video in videos:
                cleanup_validated_raw_video(int(video.pk), apply=True)
                video.refresh_from_db()
        # Finish the selected processed pass before starting any raw artifact.
        for artifact_kind in run_options.artifact_kinds:
            for video in videos:
                if video.pk in reimporting:
                    continue
                # A preceding processed pass may have completed validation cleanup.
                if run_options.apply_changes:
                    video.refresh_from_db()
                if not self._video_has_source(video, artifact_kind=artifact_kind):
                    if (
                        artifact_kind == VideoArtifactKind.PROCESSED
                        and run_options.apply_changes
                        and not run_options.inline
                    ):
                        from endoreg_db.services.jobs.video_reimport_jobs import (
                            dispatch_missing_processed_generation,
                        )

                        reimport = dispatch_missing_processed_generation(int(video.pk))
                        if reimport is not None:
                            if reimport.status in {"queued", "already_queued", "busy"}:
                                reimporting.add(video.pk)
                            result = {
                                **reimport.to_dict(),
                                "artifact_kind": artifact_kind,
                                "operation": "recover_missing_processed_generation",
                            }
                            results.append(result)
                            if not run_options.json_output:
                                self._write_result(result)
                    continue
                result, stop = self._process_artifact(
                    video_id=int(video.pk),
                    artifact_kind=artifact_kind,
                    run_options=run_options,
                    queue=queue,
                )
                results.append(result)
                if not run_options.json_output:
                    self._write_result(result)
                if stop:
                    return results
        return results

    def _process_artifact(
        self,
        *,
        video_id: int,
        artifact_kind: str,
        run_options: _RunOptions,
        queue: str,
    ) -> tuple[dict[str, Any], bool]:
        if not run_options.apply_changes:
            return self._dry_run_result(video_id, artifact_kind), False
        if run_options.inline:
            return self._inline_result(
                video_id=video_id,
                artifact_kind=artifact_kind,
                force=run_options.force,
                fail_fast=run_options.fail_fast,
            )
        return (
            self._dispatch_result(
                video_id=video_id,
                artifact_kind=artifact_kind,
                force=run_options.force,
                bulk_backfill=not run_options.video_ids and not run_options.force,
                queue=queue,
            ),
            False,
        )

    @staticmethod
    def _dry_run_result(video_id: int, artifact_kind: str) -> dict[str, Any]:
        return {
            "video_id": video_id,
            "artifact_kind": artifact_kind,
            "status": "would_materialize",
        }

    @staticmethod
    def _inline_result(
        *,
        video_id: int,
        artifact_kind: str,
        force: bool,
        fail_fast: bool,
    ) -> tuple[dict[str, Any], bool]:
        try:
            result = materialize_video_hls(
                video_id,
                artifact_kind=artifact_kind,
                force=force,
            ).as_dict()
        except Exception:
            return {
                "video_id": video_id,
                "artifact_kind": artifact_kind,
                "status": "failed",
                "error": "materialization_failed",
            }, fail_fast
        if not hls_result_is_ready(result.get("status")):
            result["materialization_status"] = result.get("status")
            result["status"] = "failed"
            result["error"] = "hls_not_ready"
            return result, fail_fast
        return result, False

    @staticmethod
    def _dispatch_result(
        *,
        video_id: int,
        artifact_kind: str,
        force: bool,
        bulk_backfill: bool,
        queue: str,
    ) -> dict[str, Any]:
        try:
            dispatch = dispatch_video_hls_materialization(
                video_id=video_id,
                artifact_kind=artifact_kind,
                force=force,
                bulk_backfill=bulk_backfill,
            )
        except Exception as exc:
            reason = database_recovery_reason(exc)
            return {
                "video_id": video_id,
                "artifact_kind": artifact_kind,
                "status": "failed",
                "error": reason or "hls_reservation_failed",
                "retryable": reason is not None,
            }
        if dispatch.queue != queue:
            raise RuntimeError(
                "HLS dispatch queue disagrees with the validated preflight queue"
            )
        result = dispatch.as_dict()
        if dispatch.status == "dispatch_failed":
            result["status"] = "failed"
        return result

    def _write_completion(
        self,
        *,
        run_options: _RunOptions,
        selected: int,
        selected_artifacts: int,
        audit: dict[str, object],
        preflight: _PreflightResult,
        results: list[dict[str, Any]],
    ) -> None:
        payload = self._payload(
            apply_changes=run_options.apply_changes,
            inline=run_options.inline,
            artifact_kind=run_options.artifact_kind,
            selected=selected,
            selected_artifacts=selected_artifacts,
            audit=audit,
            preflight=preflight,
            results=results,
        )
        if run_options.json_output:
            self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
        elif not results:
            self.stdout.write("No matching videos selected.")

    @staticmethod
    def _raise_on_failures(results: list[dict[str, Any]]) -> None:
        failures = [result for result in results if result.get("status") == "failed"]
        if failures:
            raise CommandError(
                f"HLS materialization failed for {len(failures)} artifact(s)."
            )

    @staticmethod
    def _eligible_queryset(*, artifact_kind: str) -> QuerySet[VideoFile]:
        try:
            parsed_kind = coerce_hls_artifact_kind(artifact_kind)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        queryset = VideoFile.objects.all()
        source_field = (
            "raw_file" if parsed_kind == VideoArtifactKind.RAW else "processed_file"
        )
        return (
            queryset.exclude(**{source_field: ""})
            .exclude(**{f"{source_field}__isnull": True})
            .order_by("pk")
        )

    @staticmethod
    def _video_has_source(video: VideoFile, *, artifact_kind: str) -> bool:
        parsed_kind = coerce_hls_artifact_kind(artifact_kind)
        source = (
            video.raw_file
            if parsed_kind == VideoArtifactKind.RAW
            else video.processed_file
        )
        if not source.name:
            return False
        try:
            return source.storage.exists(source.name)
        except OSError:
            return False

    @staticmethod
    def _queryset(
        *,
        artifact_kinds: tuple[str, ...],
        video_ids: list[int] | None,
        limit: int | None,
    ) -> QuerySet[VideoFile]:
        source_filter = Q()
        for artifact_kind in artifact_kinds:
            parsed_kind = coerce_hls_artifact_kind(artifact_kind)
            source_field = (
                "raw_file" if parsed_kind == VideoArtifactKind.RAW else "processed_file"
            )
            source_filter |= Q(**{f"{source_field}__isnull": False}) & ~Q(
                **{source_field: ""}
            )
            if parsed_kind == VideoArtifactKind.PROCESSED:
                source_filter |= (
                    (Q(state__anonymized=True) | Q(state__anonymization_validated=True))
                    & Q(raw_file__isnull=False)
                    & ~Q(raw_file="")
                )
        queryset = VideoFile.objects.filter(source_filter).order_by("pk")
        if VideoArtifactKind.PROCESSED.value in artifact_kinds:
            has_processed = Q(processed_file__isnull=False) & ~Q(processed_file="")
            has_review_work = (
                Q(state__anonymization_validated=True)
                | Q(state__segment_annotations_created=True)
                | Q(state__segment_annotations_validated=True)
            )
            queryset = queryset.alias(
                backfill_priority=Case(
                    When(has_processed & has_review_work, then=Value(0)),
                    When(has_processed, then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                )
            ).order_by("backfill_priority", "pk")
        return Command.apply_video_selection(
            queryset,
            video_ids=video_ids,
            limit=limit,
        )

    @staticmethod
    def _audit_summary(
        *,
        artifact_kind: str,
        video_ids: list[int] | None,
    ) -> dict[str, object]:
        all_videos = VideoFile.objects.all()
        if video_ids:
            all_videos = all_videos.filter(pk__in=video_ids)

        eligible_videos = Command._eligible_queryset(artifact_kind=artifact_kind)
        if video_ids:
            eligible_videos = eligible_videos.filter(pk__in=video_ids)

        hls_artifacts = VideoHlsArtifact.objects.filter(
            artifact_kind=artifact_kind,
            video_id__in=eligible_videos.values("pk"),
        )
        status_counter = Counter(
            str(status) for status in hls_artifacts.values_list("status", flat=True)
        )
        status_counts = {
            status: int(status_counter.get(status, 0)) for status in _HLS_STATUS_VALUES
        }
        total_count = all_videos.count()
        eligible_count = eligible_videos.count()
        hls_artifact_count = hls_artifacts.count()

        return {
            "total_videos": total_count,
            f"eligible_{artifact_kind}_videos": eligible_count,
            f"videos_without_{artifact_kind}_file": total_count - eligible_count,
            "hls_artifacts": status_counts,
            "missing_hls_artifacts": max(eligible_count - hls_artifact_count, 0),
        }

    @staticmethod
    def _preflight(*, queue: str) -> _PreflightResult:
        errors: list[str] = []
        warnings: list[str] = []

        try:
            load_master_key()
            master_key_available = True
        except (OSError, RuntimeError) as exc:
            master_key_available = False
            errors.append(str(exc))

        ffmpeg_executable = ffmpeg_wrapper.resolve_ffmpeg_executable()
        if ffmpeg_executable is None:
            errors.append("ffmpeg executable is not available")

        nginx_enabled = nginx_offload_enabled()
        if not nginx_enabled:
            warnings.append(
                "SERVE_WITH_NGINX is not enabled; HLS segments fail closed until "
                "protected-media nginx offload is configured."
            )

        return _PreflightResult(
            master_key_available=master_key_available,
            ffmpeg_available=ffmpeg_executable is not None,
            ffmpeg_executable=ffmpeg_executable or "",
            nginx_offload_enabled=nginx_enabled,
            nginx_protected_media_url=get_protected_media_url(),
            queue=queue,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    @staticmethod
    def _payload(
        *,
        apply_changes: bool,
        inline: bool,
        artifact_kind: str,
        selected: int,
        selected_artifacts: int,
        audit: dict[str, object],
        preflight: _PreflightResult,
        results: list[dict[str, Any]],
    ) -> dict[str, object]:
        return {
            "apply": apply_changes,
            "inline": inline,
            "artifact_kind": artifact_kind,
            "selected": selected,
            "selected_artifacts": selected_artifacts,
            "audit": audit,
            "preflight": preflight.as_dict(),
            "results": results,
        }

    def _write_result(self, result: dict[str, Any]) -> None:
        status = str(result.get("status") or "unknown")
        line = (
            f"video={result.get('video_id')} "
            f"kind={result.get('artifact_kind')} status={status}"
        )
        if result.get("task_id"):
            line = f"{line} task_id={result['task_id']}"
        if result.get("error"):
            line = f"{line} error={result['error']}"
        self._write_result_line(status, line)

    def _write_result_line(self, status: str, line: str) -> None:
        if status == "failed":
            self.stderr.write(self.style.ERROR(line))
        elif status in {"queued", "materialized", "already_ready", "already_queued"}:
            self.stdout.write(self.style.SUCCESS(line))
        else:
            self.stdout.write(line)
