from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import override_settings

from endoreg_db.management.commands import materialize_video_hls as command_module
from endoreg_db.models import Center, VideoFile
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.services.media.state import update_media_state
from endoreg_db.services.streaming import hls_media as hls_media
from endoreg_db.utils.paths import EndoregPathsModel
from tests.helpers.hls import FakeHlsOutputRecorder


@pytest.mark.parametrize("status", ["failed_validation", "already_materializing"])
@pytest.mark.django_db
def test_inline_backfill_non_ready_result_is_a_failure(
    status: str,
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    _patch_command_preflight(monkeypatch)
    video = _create_raw_and_processed_video(center=hls_command_center)
    stdout = StringIO()
    with (
        patch.object(
            command_module,
            "materialize_video_hls",
            return_value=hls_media.HlsMaterializationResult(
                video_id=video.pk,
                artifact_kind="processed",
                status=status,
                key_id="",
                playlist_relative_path="",
                segment_directory_relative_path="",
                segment_count=0,
            ),
        ) as materialize,
        pytest.raises(CommandError),
    ):
        call_command(
            "materialize_video_hls",
            "--apply",
            "--inline",
            "--fail-fast",
            "--json",
            stdout=stdout,
            stderr=StringIO(),
        )
    result = json.loads(stdout.getvalue())["results"][0]
    assert result["status"] == "failed"
    assert result["materialization_status"] == status
    materialize.assert_called_once_with(
        video.pk, artifact_kind="processed", force=False
    )


@pytest.mark.django_db
def test_backfill_continues_after_database_reservation_failure_and_reports_nonzero(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    from django.db import OperationalError

    _patch_command_preflight(monkeypatch)
    first = _create_processed_video(center=hls_command_center, payload=b"first")
    second = _create_processed_video(center=hls_command_center, payload=b"second")
    queue = command_module.queue_for_job_kind(
        command_module.HeavyJobKind.VIDEO_HLS_MATERIALIZATION
    )
    stdout = StringIO()
    with (
        patch.object(command_module, "ensure_secure_transport_for_job_kind"),
        patch.object(
            command_module,
            "dispatch_video_hls_materialization",
            side_effect=[
                OperationalError("protected failing row"),
                hls_media.HlsMaterializationDispatchResult(
                    video_id=second.pk,
                    artifact_kind="processed",
                    status="queued",
                    queue=queue,
                ),
            ],
        ) as dispatch,
        pytest.raises(CommandError, match="1 artifact"),
    ):
        call_command(
            "materialize_video_hls",
            "--apply",
            "--artifact-kind",
            "processed",
            "--json",
            stdout=stdout,
            stderr=StringIO(),
        )
    assert dispatch.call_count == 2
    payload = json.loads(stdout.getvalue())
    assert [result["video_id"] for result in payload["results"]] == [
        first.pk,
        second.pk,
    ]
    assert [result["status"] for result in payload["results"]] == ["failed", "queued"]
    assert payload["results"][0]["retryable"] is True
    assert "protected failing row" not in stdout.getvalue()


@pytest.fixture
def hls_command_center() -> Center:
    return Center.objects.create(
        name="hls-command-center",
        display_name="HLS Command Center",
    )


def _create_processed_video(
    *,
    center: Center,
    payload: bytes = b"hls command source",
) -> VideoFile:
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"hls-command-video-{payload.hex()}",
    )
    cast(Any, video.processed_file).save(
        "hls-command-source.mp4",
        ContentFile(payload),
        save=True,
    )
    return video


def _create_raw_video(
    *,
    center: Center,
    payload: bytes = b"raw hls command source",
) -> VideoFile:
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"raw-hls-command-video-{payload.hex()}",
    )
    cast(Any, video.raw_file).save(
        "raw-hls-command-source.mp4",
        ContentFile(payload),
        save=True,
    )
    return video


def _create_raw_and_processed_video(*, center: Center) -> VideoFile:
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash="raw-and-processed-hls-command-video",
    )
    cast(Any, video.raw_file).save(
        "raw-and-processed-source-raw.mp4",
        ContentFile(b"raw source"),
        save=False,
    )
    cast(Any, video.processed_file).save(
        "raw-and-processed-source-processed.mp4",
        ContentFile(b"processed source"),
        save=False,
    )
    video.save()
    return video


def _patch_command_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        command_module.ffmpeg_wrapper,
        "resolve_ffmpeg_executable",
        lambda: "/usr/bin/ffmpeg",
    )


@pytest.mark.django_db
def test_materialize_video_hls_command_selects_raw_artifacts(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_command_preflight(monkeypatch)
    _create_raw_video(center=hls_command_center)
    stdout = StringIO()

    call_command(
        "materialize_video_hls",
        "--artifact-kind",
        "raw",
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )

    payload = json.loads(stdout.getvalue())
    assert payload["artifact_kind"] == "raw"
    assert payload["selected"] == 1
    assert payload["audit"]["eligible_raw_videos"] == 1
    assert payload["results"][0]["status"] == "would_materialize"


@pytest.mark.django_db
def test_materialize_video_hls_command_defaults_to_both_required_artifacts(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_command_preflight(monkeypatch)
    video = _create_raw_and_processed_video(center=hls_command_center)
    stdout = StringIO()

    call_command(
        "materialize_video_hls",
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )

    payload = json.loads(stdout.getvalue())
    assert payload["artifact_kind"] == "both"
    assert payload["selected"] == 1
    assert payload["selected_artifacts"] == 2
    assert payload["audit"]["raw"]["eligible_raw_videos"] == 1
    assert payload["audit"]["processed"]["eligible_processed_videos"] == 1
    assert payload["results"] == [
        {
            "artifact_kind": "processed",
            "status": "would_materialize",
            "video_id": video.pk,
        },
        {
            "artifact_kind": "raw",
            "status": "would_materialize",
            "video_id": video.pk,
        },
    ]


@pytest.mark.django_db
def test_materialize_video_hls_command_inline_apply_materializes_both_artifacts(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_raw_and_processed_video(center=hls_command_center)
    _patch_command_preflight(monkeypatch)
    materialized_kinds: list[str] = []

    def fake_materialize_video_hls(
        video_id: int,
        *,
        artifact_kind: object,
        force: bool,
    ) -> SimpleNamespace:
        assert video_id == video.pk
        assert force is False
        selected_kind = str(artifact_kind)
        materialized_kinds.append(selected_kind)
        return SimpleNamespace(
            as_dict=lambda: {
                "video_id": video_id,
                "artifact_kind": selected_kind,
                "status": "materialized",
            }
        )

    monkeypatch.setattr(
        command_module,
        "materialize_video_hls",
        fake_materialize_video_hls,
        raising=True,
    )

    call_command(
        "materialize_video_hls",
        "--apply",
        "--inline",
        stdout=StringIO(),
        stderr=StringIO(),
    )

    assert materialized_kinds == ["processed", "raw"]


@pytest.mark.parametrize(
    "review_flag",
    [
        "anonymization_validated",
        "segment_annotations_created",
        "segment_annotations_validated",
    ],
)
@pytest.mark.django_db
def test_backfill_prioritizes_reviewed_processed_videos_before_limit(
    review_flag: str,
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_command_preflight(monkeypatch)
    raw = _create_raw_video(center=hls_command_center)
    processed = _create_processed_video(center=hls_command_center)
    reviewed = _create_processed_video(center=hls_command_center, payload=b"reviewed")
    reviewed_peer = _create_processed_video(center=hls_command_center, payload=b"peer")
    for video in (raw, reviewed, reviewed_peer):
        state = video.get_or_create_state()
        update_media_state(state, changes={review_flag: True})

    def selected_ids(
        *,
        artifact_kind: str = "both",
        limit: int | None = None,
        video_ids: list[int] | None = None,
    ) -> list[int]:
        stdout = StringIO()
        call_command(
            "materialize_video_hls",
            "--json",
            artifact_kind=artifact_kind,
            video_ids=video_ids,
            limit=limit,
            stdout=stdout,
            stderr=StringIO(),
        )
        return list(
            dict.fromkeys(
                row["video_id"] for row in json.loads(stdout.getvalue())["results"]
            )
        )

    assert selected_ids() == [reviewed.pk, reviewed_peer.pk, processed.pk, raw.pk]
    assert selected_ids(limit=1) == [reviewed.pk]
    assert selected_ids(video_ids=[raw.pk, processed.pk], limit=1) == [processed.pk]
    expected_processed = [reviewed.pk, reviewed_peer.pk, processed.pk]
    if review_flag == "anonymization_validated":
        expected_processed.append(raw.pk)  # missing processed recovery candidate
    assert selected_ids(artifact_kind="processed") == expected_processed
    assert selected_ids(artifact_kind="raw") == [raw.pk]


@pytest.mark.parametrize("mode", ["dry_run", "inline", "dispatch"])
@pytest.mark.django_db
def test_backfill_finishes_processed_pass_before_any_raw_artifact(
    mode: str,
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    _patch_command_preflight(monkeypatch)
    raw = _create_raw_video(center=hls_command_center)
    both = _create_raw_and_processed_video(center=hls_command_center)
    processed = _create_processed_video(center=hls_command_center)
    expected = [
        (both.pk, "processed"),
        (processed.pk, "processed"),
        (both.pk, "raw"),
        (raw.pk, "raw"),
    ]
    calls: list[tuple[int, str]] = []

    def materialize(
        video_id: int, *, artifact_kind: str, force: bool
    ) -> SimpleNamespace:
        assert force is False
        calls.append((video_id, artifact_kind))
        return SimpleNamespace(
            as_dict=lambda: {
                "video_id": video_id,
                "artifact_kind": artifact_kind,
                "status": "materialized",
            }
        )

    def dispatch(
        *, video_id: int, artifact_kind: str, force: bool, bulk_backfill: bool
    ) -> hls_media.HlsMaterializationDispatchResult:
        assert force is False
        calls.append((video_id, artifact_kind))
        return hls_media.HlsMaterializationDispatchResult(
            video_id=video_id,
            artifact_kind=hls_media.coerce_hls_artifact_kind(artifact_kind).value,
            status="queued",
            queue=command_module.queue_for_job_kind(
                command_module.HeavyJobKind.VIDEO_HLS_MATERIALIZATION
            ),
        )

    stdout = StringIO()
    args = ["--json"]
    if mode != "dry_run":
        args.append("--apply")
    if mode == "inline":
        args.append("--inline")
    with (
        patch.object(command_module, "ensure_secure_transport_for_job_kind"),
        patch.object(command_module, "materialize_video_hls", side_effect=materialize),
        patch.object(
            command_module, "dispatch_video_hls_materialization", side_effect=dispatch
        ),
    ):
        call_command("materialize_video_hls", *args, stdout=stdout, stderr=StringIO())

    payload = json.loads(stdout.getvalue())
    assert payload["selected"] == 3
    assert payload["selected_artifacts"] == 4
    assert [
        (row["video_id"], row["artifact_kind"]) for row in payload["results"]
    ] == expected
    assert calls == ([] if mode == "dry_run" else expected)


@pytest.mark.django_db
def test_materialize_video_hls_command_inline_apply_materializes_artifact(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_command_center)
    fake_hls = FakeHlsOutputRecorder()
    _patch_command_preflight(monkeypatch)
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    stdout = StringIO()
    call_command(
        "materialize_video_hls",
        "--video-id",
        str(video.pk),
        "--apply",
        "--inline",
        "--artifact-kind",
        "processed",
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )

    payload = json.loads(stdout.getvalue())
    assert payload["apply"] is True
    assert payload["inline"] is True
    assert payload["artifact_kind"] == "processed"
    assert payload["selected"] == 1
    assert len(payload["results"]) == 1
    result = payload["results"][0]
    assert result["video_id"] == video.pk
    assert result["status"] == "materialized"

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    assert artifact.status == VideoHlsArtifact.Status.READY.value
    assert artifact.segment_count == 1

    paths = EndoregPathsModel.from_environment()
    playlist_path = Path(paths.storage / artifact.playlist_relative_path)
    segment_dir = Path(paths.storage / artifact.segment_directory_relative_path)
    assert playlist_path.exists()
    assert (segment_dir / "seg_000.ts").exists()
    assert fake_hls.source_payloads == [b"hls command source"]
    assert not (
        paths.transcoding / "hls_output" / str(video.pk) / str(artifact.key_id)
    ).exists()


@pytest.mark.django_db
@override_settings(CELERY_BROKER_URL="rediss://localhost")
def test_materialize_video_hls_command_dispatches_each_artifact_once(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_command_center)
    _patch_command_preflight(monkeypatch)
    from endoreg_db import tasks as task_module

    dispatched: list[tuple[object, ...]] = []

    class FakeTaskDispatcher:
        def apply_async(
            self,
            *,
            args: list[object],
            queue: str,
            routing_key: str,
            priority: int,
        ) -> SimpleNamespace:
            assert priority == 9
            assert queue == "ffmpeg_media"
            assert routing_key == queue
            dispatched.append(tuple(args))
            return SimpleNamespace(id="hls-task-1")

    monkeypatch.setattr(
        task_module,
        "video_hls_materialization",
        FakeTaskDispatcher(),
    )

    first_stdout = StringIO()
    call_command(
        "materialize_video_hls",
        "--apply",
        "--artifact-kind",
        "processed",
        "--json",
        stdout=first_stdout,
        stderr=StringIO(),
    )
    second_stdout = StringIO()
    call_command(
        "materialize_video_hls",
        "--apply",
        "--artifact-kind",
        "processed",
        "--json",
        stdout=second_stdout,
        stderr=StringIO(),
    )

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    assert dispatched == [
        (
            video.pk,
            "processed",
            False,
            artifact.pk,
            str(artifact.key_id),
        )
    ]
    assert json.loads(first_stdout.getvalue())["results"][0]["status"] == "queued"
    assert (
        json.loads(second_stdout.getvalue())["results"][0]["status"] == "already_queued"
    )
    assert artifact.status == VideoHlsArtifact.Status.QUEUED.value


@pytest.mark.django_db
def test_materialize_video_hls_command_dry_run_reports_bulk_audit(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_command_preflight(monkeypatch)
    VideoFile.objects.create(
        center=hls_command_center,
        raw_video_hash="hls-command-without-processed-file",
    )
    ready_video = _create_processed_video(
        center=hls_command_center,
        payload=b"ready hls command source",
    )
    failed_video = _create_processed_video(
        center=hls_command_center,
        payload=b"failed hls command source",
    )
    _create_processed_video(
        center=hls_command_center,
        payload=b"missing hls command source",
    )
    VideoHlsArtifact.objects.create(
        video=ready_video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.READY.value,
    )
    VideoHlsArtifact.objects.create(
        video=failed_video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.FAILED.value,
        error_code=VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED.value,
    )

    # Historical failures must neither erase missing videos nor mask readiness.
    for previous in (ready_video, failed_video):
        VideoHlsArtifact.objects.create(
            video=previous,
            artifact_kind="processed",
            status="failed",
            error_code=VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED,
        )

    stdout = StringIO()
    call_command(
        "materialize_video_hls",
        "--artifact-kind",
        "processed",
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )

    payload = json.loads(stdout.getvalue())
    assert payload["apply"] is False
    assert payload["artifact_kind"] == "processed"
    assert payload["selected"] == 3
    assert payload["audit"] == {
        "total_videos": 4,
        "eligible_processed_videos": 3,
        "videos_without_processed_file": 1,
        "hls_artifacts": {
            "queued": 0,
            "materializing": 0,
            "validated": 0,
            "ready": 1,
            "superseded": 0,
            "failed": 1,
        },
        "missing_hls_artifacts": 1,
    }
    assert payload["preflight"]["master_key_available"] is True
    assert payload["preflight"]["ffmpeg_available"] is True
    assert [result["status"] for result in payload["results"]] == [
        "would_materialize",
        "would_materialize",
        "would_materialize",
    ]


@pytest.mark.django_db
def test_materialize_video_hls_command_apply_fails_closed_on_preflight_error(
    hls_command_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_command_center)
    monkeypatch.setattr(command_module, "load_master_key", lambda: b"0" * 32)
    monkeypatch.setattr(
        command_module.ffmpeg_wrapper,
        "resolve_ffmpeg_executable",
        lambda: None,
    )

    stdout = StringIO()
    with pytest.raises(CommandError, match="ffmpeg executable is not available"):
        call_command(
            "materialize_video_hls",
            "--video-id",
            str(video.pk),
            "--apply",
            "--inline",
            "--artifact-kind",
            "processed",
            "--json",
            stdout=stdout,
            stderr=StringIO(),
        )

    payload = json.loads(stdout.getvalue())
    assert payload["preflight"]["ffmpeg_available"] is False
    assert payload["preflight"]["errors"] == ["ffmpeg executable is not available"]
    assert payload["results"] == []
    assert not VideoHlsArtifact.objects.filter(video=video).exists()


@pytest.mark.django_db
def test_backfill_rejects_missing_and_empty_sources_without_dispatch(
    hls_command_center: Center,
) -> None:
    missing = _create_processed_video(center=hls_command_center)
    VideoFile.objects.filter(pk=missing.pk).update(processed_file="private-source.mp4")
    _create_processed_video(center=hls_command_center, payload=b"")
    for apply in (False, True):
        stdout = StringIO()

        def run() -> None:
            call_command(
                "materialize_video_hls",
                "--json",
                "--inline",
                apply=apply,
                stdout=stdout,
                stderr=StringIO(),
            )

        if apply:
            with pytest.raises(CommandError, match="2 artifact"):
                run()
        else:
            run()
        payload = json.loads(stdout.getvalue())
        assert payload["selected_artifacts"] == 2
        assert payload["outcomes"] == {"missing_source": 1, "unreadable_source": 1}
        assert "private-source" not in stdout.getvalue()
        assert not VideoHlsArtifact.objects.exists()
