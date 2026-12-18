from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Protocol, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group, User
from django.core.files.base import ContentFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from endoreg_db.models import Center, Examiner, PortalUserInfo, VideoFile
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.models.media.operation_lease import MediaOperationLease
from endoreg_db.services.streaming import hls_media as hls_media
from endoreg_db.services.video_files import source_hash
from endoreg_db.utils.file_operations import (
    atomic_write_file,
    safe_rmtree,
    safe_unlink_file,
)
from endoreg_db.views import access_control
from endoreg_db.views.video import hls_stream
from tests.helpers.hls import FakeHlsOutputRecorder
from endoreg_db.services.media.state import update_media_state
from tests.helpers.media_states import grant_cross_center_read

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("artifact_kind", ["raw", "processed"])
@pytest.mark.parametrize("resource", ["playlist", "key", "segment"])
def test_hls_playback_avoids_timeline_payload_and_reuses_verified_source(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
    artifact_kind: str,
    resource: str,
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
    if artifact_kind == "raw":
        video = hls_artifact.video
        video.raw_file.save("raw.mp4", ContentFile(b"raw source"), save=True)
        hls_media.materialize_video_hls(video.pk, artifact_kind="raw")
        hls_artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="raw")
    events = _record_source_reads(monkeypatch)
    user = User.objects.create_user(username="hls-query-budget-reader")
    previous_expiry = None
    for _ in range(2):
        request = _authenticated_request(f"/?type={artifact_kind}", user)
        with CaptureQueriesContext(connection) as queries:
            if resource == "playlist":
                response = hls_stream.HLSPlaylistView.as_view()(
                    request,
                    pk=hls_artifact.video_id,
                )
            elif resource == "key":
                response = hls_stream.HLSKeyView.as_view()(
                    request,
                    pk=hls_artifact.video_id,
                    key_id=hls_artifact.key_id,
                )
            else:
                response = hls_stream.HLSSegmentView.as_view()(
                    request,
                    pk=hls_artifact.video_id,
                    key_id=hls_artifact.key_id,
                    segment_name="seg_000.ts",
                )
        assert response.status_code == 200
        metadata_reads = [
            query["sql"]
            for query in queries
            if '"endoreg_db_videofile"."meta"' in query["sql"]
        ]
        assert not metadata_reads, (
            f"Loaded timeline payload {len(metadata_reads)} times"
        )
        lease = MediaOperationLease.objects.get(video_id=hls_artifact.video_id)
        if previous_expiry is not None:
            assert lease.expires_at > previous_expiry
        previous_expiry = lease.expires_at
    assert events.count("read") == 1


def test_hls_key_and_segment_do_not_rescan_the_generation(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")

    def reject_scan(artifact: VideoHlsArtifact) -> bool:
        raise AssertionError("key/segment request scanned the entire generation")

    monkeypatch.setattr(hls_media, "_ready_artifact_paths_exist", reject_scan)
    user = User.objects.create_user(username="bounded-hls-reader")
    for view, extra in (
        (hls_stream.HLSKeyView, {}),
        (hls_stream.HLSSegmentView, {"segment_name": "seg_000.ts"}),
    ):
        response = view.as_view()(
            _authenticated_request("/", user),
            pk=hls_artifact.video_id,
            key_id=hls_artifact.key_id,
            **extra,
        )
        assert response.status_code == 200


@pytest.mark.parametrize(
    "damage",
    ["playlist", "directory", "generation", "source_hash", "key", "other_video"],
)
def test_hls_resource_lookup_rechecks_identity_and_root_paths(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    video_pk = hls_artifact.video_id
    key_id = hls_artifact.key_id
    if damage == "playlist":
        safe_unlink_file(hls_media.hls_playlist_path(hls_artifact))
    elif damage == "directory":
        safe_rmtree(hls_media.hls_segment_path(hls_artifact, "seg_000.ts").parent)
    elif damage == "generation":
        VideoHlsArtifact.objects.filter(pk=hls_artifact.pk).update(
            source_generation_id=uuid4()
        )
    elif damage == "source_hash":
        VideoHlsArtifact.objects.filter(pk=hls_artifact.pk).update(
            source_content_hash="0" * 64
        )
    elif damage == "key":
        key_id = uuid4()
    else:
        video_pk = VideoFile.objects.create(
            raw_video_hash="other-hls-video", center=hls_artifact.video.center
        ).pk
    user = User.objects.create_user(username="invalid-hls-resource-reader")
    for view, extra in (
        (hls_stream.HLSKeyView, {}),
        (hls_stream.HLSSegmentView, {"segment_name": "seg_000.ts"}),
    ):
        response = view.as_view()(
            _authenticated_request("/", user),
            pk=video_pk,
            key_id=key_id,
            **extra,
        )
        assert response.status_code == 404
        assert "X-Accel-Redirect" not in response.headers


def test_hls_missing_requested_segment_fails_closed_and_full_readiness_rejects_it(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    safe_unlink_file(hls_media.hls_segment_path(hls_artifact, "seg_000.ts"))
    user = User.objects.create_user(username="missing-hls-segment-reader")
    response = hls_stream.HLSSegmentView.as_view()(
        _authenticated_request("/", user),
        pk=hls_artifact.video_id,
        key_id=hls_artifact.key_id,
        segment_name="seg_000.ts",
    )
    assert response.status_code == 404
    assert "X-Accel-Redirect" not in response.headers
    with pytest.raises(FileNotFoundError, match="files are missing"):
        hls_media.get_ready_hls_artifact(video=hls_artifact.video)


def test_hls_legacy_identity_is_rejected_without_hashing_source(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    VideoHlsArtifact.objects.filter(pk=hls_artifact.pk).update(source_content_hash="")

    def reject_source_read(*args: object, **kwargs: object) -> str:
        raise AssertionError("legacy identity rejection read the complete source")

    monkeypatch.setattr(hls_media, "_source_content_hash", reject_source_read)
    with pytest.raises(FileNotFoundError, match="source identity is stale"):
        hls_media.get_ready_hls_artifact(
            video=hls_artifact.video,
            key_id=hls_artifact.key_id,
        )


_HLS_VIEW_CASES = (
    pytest.param(hls_stream.HLSPlaylistView, False, {}, id="playlist"),
    pytest.param(hls_stream.HLSKeyView, True, {}, id="key"),
    pytest.param(
        hls_stream.HLSSegmentView, True, {"segment_name": "seg_000.ts"}, id="segment"
    ),
)


def _call_hls_view(
    view_class: type[Any],
    key_addressed: bool,
    extra: dict[str, str],
    hls_artifact: VideoHlsArtifact,
    request: Any,
) -> Any:
    kwargs: dict[str, object] = {"pk": hls_artifact.video_id, **extra}
    if key_addressed:
        kwargs["key_id"] = hls_artifact.key_id
    return view_class.as_view()(request, **kwargs)


def _record_source_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    events: list[str] = []
    read_source = source_hash.get_file_hash
    lock_video = VideoFile.objects.select_for_update

    def recording_read(file: Any) -> str:
        events.append("read")
        return read_source(file)

    def recording_lock(*args: Any, **kwargs: Any) -> Any:
        events.append("lock")
        return lock_video(*args, **kwargs)

    source_hash._reset_after_fork()  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(source_hash, "get_file_hash", recording_read)
    monkeypatch.setattr(VideoFile.objects, "select_for_update", recording_lock)
    return events


@pytest.mark.parametrize(("view_class", "key_addressed", "extra"), _HLS_VIEW_CASES)
def test_hls_source_is_read_once_before_the_video_row_lock(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
    view_class: type[Any],
    key_addressed: bool,
    extra: dict[str, str],
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
    events = _record_source_reads(monkeypatch)
    user = User.objects.create_user(username="hls-prelock-source-reader")
    request = _authenticated_request("/", user)

    response = _call_hls_view(view_class, key_addressed, extra, hls_artifact, request)

    assert response.status_code == 200
    # One full read precedes every row lock (lookup and lease renewal); the
    # locked identity check reuses the digest instead of reading again.
    assert events[0] == "read"
    assert events.count("read") == 1
    assert "lock" in events


@pytest.mark.parametrize(("view_class", "key_addressed", "extra"), _HLS_VIEW_CASES[1:])
def test_hls_legacy_identity_is_not_read_before_the_video_row_lock(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
    view_class: type[Any],
    key_addressed: bool,
    extra: dict[str, str],
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    VideoHlsArtifact.objects.filter(pk=hls_artifact.pk).update(source_content_hash="")
    events = _record_source_reads(monkeypatch)
    user = User.objects.create_user(username="hls-legacy-prelock-reader")
    request = _authenticated_request("/", user)

    response = _call_hls_view(view_class, key_addressed, extra, hls_artifact, request)

    assert response.status_code == 404
    assert "read" not in events


@pytest.mark.parametrize(("view_class", "key_addressed", "extra"), _HLS_VIEW_CASES)
def test_hls_source_is_not_read_for_requests_outside_center_scope(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
    view_class: type[Any],
    key_addressed: bool,
    extra: dict[str, str],
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    events = _record_source_reads(monkeypatch)

    def resolve_other_center(_user: object) -> int:
        return int(hls_artifact.video.center_id) + 1

    monkeypatch.setattr(
        access_control, "resolve_allowed_center_id", resolve_other_center
    )
    user = User.objects.create_user(username="hls-out-of-scope-prelock-reader")
    request = _authenticated_request("/", user)
    user.is_staff = False

    response = _call_hls_view(view_class, key_addressed, extra, hls_artifact, request)

    assert response.status_code == 403
    assert events == []


class _GroupRelation(Protocol):
    def add(self, *groups: Group) -> None: ...


class _UserWithGroups(Protocol):
    groups: _GroupRelation


@pytest.fixture
def hls_view_center() -> Center:
    return Center.objects.create(
        name="hls-view-center",
        display_name="HLS View Center",
    )


def _create_processed_video(center: Center) -> VideoFile:
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash="hls-view-video",
    )
    cast(Any, video.processed_file).save(
        "view-source.mp4",
        ContentFile(b"view source payload"),
        save=True,
    )
    state = video.get_or_create_state()
    update_media_state(state, changes={"anonymized": True, "processing_error": False})
    return video


@pytest.fixture
def hls_artifact(
    hls_view_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> VideoHlsArtifact:
    video = _create_processed_video(hls_view_center)
    fake_hls = FakeHlsOutputRecorder(include_version_tag=False)
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    return VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")


def _authenticated_request(
    path: str,
    user: User,
    *,
    origin: str | None = None,
    global_access: bool = True,
) -> Any:
    # Staff users are intentionally cross-center operators in the production
    # access-control contract. Center-scoped denial is covered separately.
    user.is_staff = global_access
    factory = APIRequestFactory()
    if origin is None:
        request = factory.get(path)
    else:
        request = factory.get(path, HTTP_ORIGIN=origin)
    force_authenticate(cast(Any, request), user=user)
    return request


def _artifact_video_pk(hls_artifact: VideoHlsArtifact) -> int:
    hls_video = cast(Any, hls_artifact).video
    return hls_video.pk


def _assert_no_cors_headers(response: Any) -> None:
    assert "Access-Control-Allow-Origin" not in response.headers
    assert "Access-Control-Allow-Credentials" not in response.headers


def _assert_explicit_credentialed_cors(response: Any, origin: str) -> None:
    assert response["Access-Control-Allow-Origin"] == origin
    assert response["Access-Control-Allow-Origin"] != "*"
    assert response["Access-Control-Allow-Credentials"] == "true"


def test_hls_playlist_and_segment_use_nginx_accel_after_authz(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DJANGO_CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
    user = User.objects.create_user(username="hls-reader")
    video_pk = _artifact_video_pk(hls_artifact)

    playlist_response = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/",
            user,
        ),
        pk=video_pk,
    )
    assert playlist_response.status_code == 200
    assert cast(Any, playlist_response).content == b""
    assert (
        playlist_response["X-Accel-Redirect"]
        == f"/protected_media/{hls_artifact.playlist_relative_path}"
    )
    assert playlist_response["Cache-Control"] == "no-store, private"
    assert playlist_response["X-Content-Type-Options"] == "nosniff"
    _assert_no_cors_headers(playlist_response)

    segment_response = hls_stream.HLSSegmentView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/segments/"
            f"{hls_artifact.key_id}/seg_000.ts",
            user,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
        segment_name="seg_000.ts",
    )
    assert segment_response.status_code == 200
    assert cast(Any, segment_response).content == b""
    assert (
        segment_response["X-Accel-Redirect"] == "/protected_media/"
        f"{hls_artifact.segment_directory_relative_path}/seg_000.ts"
    )
    assert segment_response["Cache-Control"] == hls_stream.HLS_SEGMENT_CACHE_CONTROL
    assert segment_response["X-Content-Type-Options"] == "nosniff"
    assert "public" not in segment_response["Cache-Control"]
    _assert_no_cors_headers(segment_response)
    lease_types = set(
        MediaOperationLease.objects.filter(video_id=video_pk).values_list(
            "metadata__file_type",
            flat=True,
        )
    )
    assert lease_types == {"hls_processed_playlist", "hls_processed_segment"}


def test_hls_playlist_access_renews_one_media_operation_lease(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
    user = User.objects.create_user(username="hls-lease-renewal-reader")
    video_pk = _artifact_video_pk(hls_artifact)
    view = hls_stream.HLSPlaylistView.as_view()

    first = view(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/",
            user,
        ),
        pk=video_pk,
    )
    first_lease = MediaOperationLease.objects.get(
        video_id=video_pk,
        metadata__file_type="hls_processed_playlist",
    )
    first_expiry = first_lease.expires_at
    second = view(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/",
            user,
        ),
        pk=video_pk,
    )

    first_lease.refresh_from_db()
    assert first.status_code == 200
    assert second.status_code == 200
    assert first_lease.expires_at >= first_expiry
    assert (
        MediaOperationLease.objects.filter(
            video_id=video_pk,
            metadata__file_type="hls_processed_playlist",
        ).count()
        == 1
    )


def test_hls_playlist_demand_dispatches_one_materialization_task(
    hls_view_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db import tasks as task_module

    video = _create_processed_video(hls_view_center)
    user = User.objects.create_user(username="hls-on-demand-reader")
    dispatched: list[tuple[object, ...]] = []

    class FakeTaskDispatcher:
        def apply_async(
            self,
            *,
            args: list[object],
            queue: str,
            routing_key: str,
        ) -> SimpleNamespace:
            assert queue == "ffmpeg_media"
            assert routing_key == queue
            dispatched.append(tuple(args))
            return SimpleNamespace(id="on-demand-hls-task")

    monkeypatch.setattr(
        task_module,
        "video_hls_materialization",
        FakeTaskDispatcher(),
    )
    view = hls_stream.HLSPlaylistView.as_view()

    first = view(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video.pk}/hls/playlist/",
            user,
        ),
        pk=video.pk,
    )
    second = view(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video.pk}/hls/playlist/",
            user,
        ),
        pk=video.pk,
    )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first["Retry-After"] == str(hls_stream.HLS_PENDING_RETRY_AFTER_SECONDS)
    assert first["Cache-Control"] == "no-store, private"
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
    assert artifact.status == VideoHlsArtifact.Status.QUEUED.value


@pytest.mark.parametrize("damage", ["legacy", "header"])
def test_hls_playlist_rejects_legacy_ready_and_queues_identity_bound_attempt(
    damage: str,
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db import tasks as task_module

    if damage == "legacy":
        VideoHlsArtifact.objects.filter(pk=hls_artifact.pk).update(
            source_content_hash=""
        )
    else:
        playlist = hls_media.hls_playlist_path(hls_artifact)
        atomic_write_file(
            destination=playlist,
            content=[playlist.read_bytes().replace(b"#EXTM3U", b"#broken")],
        )
    video = hls_artifact.video
    user = User.objects.create_user(username="hls-legacy-identity-reader")
    dispatched: list[tuple[object, ...]] = []

    class FakeTaskDispatcher:
        def apply_async(
            self,
            *,
            args: list[object],
            queue: str,
            routing_key: str,
        ) -> SimpleNamespace:
            assert queue == "ffmpeg_media"
            assert routing_key == queue
            dispatched.append(tuple(args))
            return SimpleNamespace(id="legacy-replacement-task")

    monkeypatch.setattr(
        task_module,
        "video_hls_materialization",
        FakeTaskDispatcher(),
    )

    response = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video.pk}/hls/playlist/",
            user,
        ),
        pk=video.pk,
    )

    replacement = VideoHlsArtifact.objects.get(
        video=video,
        artifact_kind="processed",
        status=VideoHlsArtifact.Status.QUEUED.value,
    )
    assert response.status_code == 202
    assert dispatched == [
        (
            video.pk,
            "processed",
            False,
            replacement.pk,
            str(replacement.key_id),
        )
    ]


def test_hls_playlist_dispatch_failure_is_private_and_retryable(
    hls_view_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db import tasks as task_module

    video = _create_processed_video(hls_view_center)
    user = User.objects.create_user(username="hls-dispatch-failure-reader")

    class FailingTaskDispatcher:
        def apply_async(
            self,
            *,
            args: list[object],
            queue: str,
            routing_key: str,
        ) -> SimpleNamespace:
            del args, queue, routing_key
            raise RuntimeError("broker unavailable")

    monkeypatch.setattr(
        task_module,
        "video_hls_materialization",
        FailingTaskDispatcher(),
    )

    response = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video.pk}/hls/playlist/",
            user,
        ),
        pk=video.pk,
    )

    assert response.status_code == 503
    assert response["Retry-After"] == str(hls_stream.HLS_PENDING_RETRY_AFTER_SECONDS)
    assert response["Cache-Control"] == "no-store, private"
    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.error_code == VideoHlsArtifact.ErrorCode.DISPATCH_FAILED.value


@pytest.mark.django_db(transaction=True)
def test_hls_playlist_and_key_serve_same_origin_without_cors_headers(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DJANGO_CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("SERVE_WITH_NGINX", raising=False)
    user = User.objects.create_user(username="hls-same-origin-reader")
    video_pk = _artifact_video_pk(hls_artifact)

    playlist_response = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/",
            user,
        ),
        pk=video_pk,
    )
    assert playlist_response.status_code == 200
    assert playlist_response["Content-Type"] == "application/vnd.apple.mpegurl"
    assert playlist_response["Cache-Control"] == "no-store, private"
    assert playlist_response["X-Content-Type-Options"] == "nosniff"
    _assert_no_cors_headers(playlist_response)
    playlist_response.close()

    key_response = hls_stream.HLSKeyView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/key/{hls_artifact.key_id}/",
            user,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
    )
    assert key_response.status_code == 200
    assert len(cast(Any, key_response).content) == hls_media.HLS_CONTENT_KEY_BYTES
    assert key_response["Cache-Control"] == "no-store, private"
    assert key_response["X-Content-Type-Options"] == "nosniff"
    _assert_no_cors_headers(key_response)


def test_hls_segment_fails_closed_without_nginx_offload(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DJANGO_CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("SERVE_WITH_NGINX", raising=False)
    user = User.objects.create_user(username="hls-no-nginx-reader")
    video_pk = _artifact_video_pk(hls_artifact)

    segment_response = hls_stream.HLSSegmentView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/segments/"
            f"{hls_artifact.key_id}/seg_000.ts",
            user,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
        segment_name="seg_000.ts",
    )
    assert segment_response.status_code == 404
    assert "X-Accel-Redirect" not in segment_response.headers
    assert segment_response["Content-Type"] != "video/mp2t"
    _assert_no_cors_headers(segment_response)


@pytest.mark.django_db(transaction=True)
def test_hls_views_preserve_configured_cross_origin_cors(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frontend_origin = "http://frontend.test"
    monkeypatch.setenv("DJANGO_CORS_ALLOWED_ORIGINS", frontend_origin)
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
    user = User.objects.create_user(username="hls-cross-origin-reader")
    video_pk = _artifact_video_pk(hls_artifact)

    playlist_response = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/",
            user,
            origin=frontend_origin,
        ),
        pk=video_pk,
    )
    assert playlist_response.status_code == 200
    _assert_explicit_credentialed_cors(playlist_response, frontend_origin)
    playlist_response.close()

    key_response = hls_stream.HLSKeyView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/key/{hls_artifact.key_id}/",
            user,
            origin=frontend_origin,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
    )
    assert key_response.status_code == 200
    _assert_explicit_credentialed_cors(key_response, frontend_origin)

    segment_response = hls_stream.HLSSegmentView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/segments/"
            f"{hls_artifact.key_id}/seg_000.ts",
            user,
            origin=frontend_origin,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
        segment_name="seg_000.ts",
    )
    assert segment_response.status_code == 200
    assert (
        segment_response["X-Accel-Redirect"] == "/protected_media/"
        f"{hls_artifact.segment_directory_relative_path}/seg_000.ts"
    )
    assert segment_response["Cache-Control"] == hls_stream.HLS_SEGMENT_CACHE_CONTROL
    assert "public" not in segment_response["Cache-Control"]
    _assert_explicit_credentialed_cors(segment_response, frontend_origin)


def test_hls_key_view_returns_ephemeral_uncached_key(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DJANGO_CORS_ALLOWED_ORIGINS", raising=False)
    user = User.objects.create_user(username="hls-key-reader")
    video_pk = _artifact_video_pk(hls_artifact)

    response = hls_stream.HLSKeyView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/key/{hls_artifact.key_id}/",
            user,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
    )

    assert response.status_code == 200
    assert len(cast(Any, response).content) == hls_media.HLS_CONTENT_KEY_BYTES
    assert response["Content-Type"] == "application/octet-stream"
    assert response["Cache-Control"] == "no-store, private"
    assert response["Pragma"] == "no-cache"
    assert response["Expires"] == "0"
    assert response["X-Content-Type-Options"] == "nosniff"
    _assert_no_cors_headers(response)


def test_hls_playlist_rejects_raw_artifact_request(
    hls_artifact: VideoHlsArtifact,
) -> None:
    user = User.objects.create_user(username="hls-raw-reader")
    video_pk = _artifact_video_pk(hls_artifact)

    response = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/?type=raw",
            user,
        ),
        pk=video_pk,
    )

    assert response.status_code == 404


def test_center_user_can_stream_ready_raw_hls_from_assigned_center(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SERVE_WITH_NGINX", raising=False)
    video = hls_artifact.video
    video.raw_file.save(
        "raw-view-source.mp4",
        ContentFile(b"raw view source payload"),
        save=True,
    )
    fake_hls = FakeHlsOutputRecorder(include_version_tag=False)
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    hls_media.materialize_video_hls(video.pk, artifact_kind="raw")

    user = User.objects.create_user(username="center-raw-reader")
    cast(_UserWithGroups, user).groups.add(Group.objects.create(name="video:read"))
    examiner = Examiner.objects.create(
        first_name="Center",
        last_name="Reader",
        center=video.center,
        hash="center-raw-reader-hash",
        is_real_person=False,
    )
    PortalUserInfo.objects.create(user=user, examiner=examiner)
    request = _authenticated_request(
        f"/endoreg-api/media/videos/{video.pk}/hls/playlist/?type=raw",
        user,
    )
    user.is_staff = False

    response = hls_stream.HLSPlaylistView.as_view()(request, pk=video.pk)

    assert response.status_code == 200
    assert response["Content-Type"] == hls_stream.HLS_PLAYLIST_CONTENT_TYPE
    response.close()


def test_hls_playlist_rejects_video_outside_user_center_scope(
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User.objects.create_user(username="hls-wrong-center-reader")
    video_pk = _artifact_video_pk(hls_artifact)
    request = _authenticated_request(
        f"/endoreg-api/media/videos/{video_pk}/hls/playlist.m3u8",
        user,
    )
    user.is_staff = False

    def resolve_other_center(_user: object) -> int:
        return int(hls_artifact.video.center_id) + 1

    monkeypatch.setattr(
        access_control,
        "resolve_allowed_center_id",
        resolve_other_center,
    )

    response = hls_stream.HLSPlaylistView.as_view()(request, pk=video_pk)

    assert response.status_code == 403


@override_settings(ENDOREG_DEPLOYMENT_ROLE="central_hub")
@pytest.mark.parametrize(
    ("reviewed", "granted"), [(False, True), (True, False), (True, True)]
)
def test_hub_processed_playlist_key_and_segment_require_review_and_grant(
    reviewed: bool,
    granted: bool,
    hls_artifact: VideoHlsArtifact,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVE_WITH_NGINX", "true")
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
    user = User.objects.create_user(username="centerless-hub-hls-reader")
    if granted:
        grant_cross_center_read(user)
    if reviewed:
        hls_artifact.video.get_or_create_state().mark_anonymization_validated()
    video_pk = _artifact_video_pk(hls_artifact)

    playlist = hls_stream.HLSPlaylistView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/playlist/",
            user,
            global_access=False,
        ),
        pk=video_pk,
    )
    key = hls_stream.HLSKeyView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/key/{hls_artifact.key_id}/",
            user,
            global_access=False,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
    )
    segment = hls_stream.HLSSegmentView.as_view()(
        _authenticated_request(
            f"/endoreg-api/media/videos/{video_pk}/hls/segments/"
            f"{hls_artifact.key_id}/seg_000.ts",
            user,
            global_access=False,
        ),
        pk=video_pk,
        key_id=hls_artifact.key_id,
        segment_name="seg_000.ts",
    )

    expected = 200 if granted and reviewed else 403
    assert playlist.status_code == expected
    assert key.status_code == expected
    assert segment.status_code == expected


@override_settings(ENDOREG_DEPLOYMENT_ROLE="central_hub")
def test_central_hub_processed_playlist_rejects_anonymous_user(
    hls_artifact: VideoHlsArtifact,
) -> None:
    video_pk = _artifact_video_pk(hls_artifact)
    request = APIRequestFactory().get(
        f"/endoreg-api/media/videos/{video_pk}/hls/playlist/"
    )

    response = hls_stream.HLSPlaylistView.as_view()(request, pk=video_pk)

    assert response.status_code == 403


@override_settings(DEBUG=False)
def test_hls_playlist_permission_denial_happens_before_artifact_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("DJANGO_DEBUG", "false")

    def fail_if_handler_resolves_video(pk: int | str | None) -> VideoFile:
        _ = pk
        raise AssertionError("HLS handler resolved video before permission denial")

    monkeypatch.setattr(hls_stream, "_get_video_or_404", fail_if_handler_resolves_video)

    request = APIRequestFactory().get("/endoreg-api/media/videos/1/hls/playlist/")
    response = hls_stream.HLSPlaylistView.as_view()(request, pk=1)

    assert response.status_code == 403


@pytest.mark.parametrize("publish_fails", [False, True])
def test_playback_promotes_bulk_backfill_once_and_late_delivery_is_harmless(
    publish_fails: bool,
    hls_view_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db import tasks as task_module
    from endoreg_db.services.jobs import heavy_jobs

    video = _create_processed_video(hls_view_center)
    user = User.objects.create_user(username="hls-promotion-reader")
    priorities: list[int | None] = []
    deliveries: list[list[object]] = []

    class FakeTaskDispatcher:
        def apply_async(
            self,
            *,
            args: list[object],
            queue: str,
            routing_key: str,
            priority: int | None = None,
        ) -> SimpleNamespace:
            priorities.append(priority)
            if publish_fails and len(priorities) == 2:
                raise OSError("broker unavailable")
            deliveries.append(args)
            return SimpleNamespace(id="promotion-task")

    real_task = task_module.video_hls_materialization

    def allow_transport(kind: object) -> None:
        del kind

    monkeypatch.setattr(
        heavy_jobs, "ensure_secure_transport_for_job_kind", allow_transport
    )
    monkeypatch.setattr(task_module, "video_hls_materialization", FakeTaskDispatcher())
    view = hls_stream.HLSPlaylistView.as_view()

    def poll() -> int:
        return view(
            _authenticated_request(
                f"/endoreg-api/media/videos/{video.pk}/hls/playlist/", user
            ),
            pk=video.pk,
        ).status_code

    with override_settings(CELERY_BROKER_URL="rediss://localhost"):
        hls_media.dispatch_video_hls_materialization(
            video_id=video.pk, bulk_backfill=True
        )
        assert [poll() for _ in range(3)] == [202, 202, 202]
        hls_media.dispatch_video_hls_materialization(
            video_id=video.pk, bulk_backfill=True
        )

    # A failed promotion keeps the bulk job and is retried by the next poll.
    assert priorities == ([9, None, None] if publish_fails else [9, None])
    assert deliveries[0] == deliveries[1]
    artifact = VideoHlsArtifact.objects.get(video=video)
    assert artifact.status == VideoHlsArtifact.Status.QUEUED.value
    assert artifact.bulk_backfill is False

    hls_media.mark_hls_materialization_dispatch_failed(
        artifact_id=artifact.pk, expected_key_id=artifact.key_id, error="settled"
    )
    late = real_task.run(
        video.pk, "processed", False, artifact.pk, str(artifact.key_id)
    )
    assert late["status"] == "already_settled"
    artifact.refresh_from_db()
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value


def test_every_other_media_queue_task_yields_to_playback() -> None:
    from endoreg_db import tasks as task_module
    from endoreg_db.services.jobs.heavy_jobs import MediaJobPriority

    assert not task_module.video_hls_materialization.priority
    for task in (
        task_module.run_video_upload_import_task,
        task_module.run_video_reimport_task,
        task_module.run_frame_annotation_export_task,
        task_module.run_video_fps_normalization_task,
        task_module.run_video_anonymization_correction_task,
        task_module.run_video_post_validation_rebuild_task,
    ):
        assert task.priority == MediaJobPriority.BACKGROUND
