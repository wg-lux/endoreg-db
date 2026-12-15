from __future__ import annotations

import pytest

from endoreg_db.authz.policy import get_needed_role, requires_explicit_role, satisfies


def test_decoded_frame_stream_route_is_video_read_scoped():
    assert get_needed_role("video-frame-decoded-stream", "GET") == "video:read"
    assert get_needed_role("video-frame-decoded-stream", "POST") == "video:write"


def test_quarantine_routes_are_anonymization_scoped():
    assert get_needed_role("quarantine-item-list", "GET") == "anonymization:read"
    assert get_needed_role("quarantine-sync", "POST") == "anonymization:write"
    assert (
        get_needed_role("quarantine-approve-deletion", "POST") == "anonymization:write"
    )
    assert get_needed_role("quarantine-reap-approved", "POST") == "anonymization:write"


@pytest.mark.parametrize(
    ("route", "verb", "scope"),
    [
        ("media-recovery-run-list", "GET", "read"),
        ("media-recovery-run-list", "POST", "write"),
        ("media-recovery-run-detail", "GET", "read"),
        ("media-recovery-run-decisions", "POST", "write"),
        ("media-recovery-run-apply", "POST", "write"),
        ("media-recovery-run-cancel", "POST", "write"),
        ("media-recovery-quarantine-list", "GET", "read"),
        ("media-recovery-quarantine-purge", "POST", "write"),
        ("media-recovery-dismiss-notice", "POST", "write"),
        ("media-recovery-display-label", "GET", "write"),
        ("media-recovery-display-label", "HEAD", "write"),
    ],
)
def test_recovery_routes_require_explicit_maintenance_scope(
    route: str, verb: str, scope: str
) -> None:
    needed = get_needed_role(route, verb)
    assert needed == f"maintenance:{scope}"
    assert requires_explicit_role(route)
    assert not satisfies(
        {"data:write", "anonymization:write", "endoregdb_user"},
        needed,
        allow_generic=False,
    )
    assert satisfies({"maintenance:write"}, needed, allow_generic=False)


def test_identity_revalidation_requires_anonymization_write() -> None:
    route = "video-identity-revalidation"
    assert get_needed_role(route, "POST") == "anonymization:write"
    assert requires_explicit_role(route)


def test_study_cohort_preview_is_patient_read_scoped() -> None:
    assert get_needed_role("study-cohort-preview", "GET") == "patient:read"


@pytest.mark.parametrize(
    "route_name",
    (
        "video-hls-playlist-m3u8",
        "video-hls-playlist",
        "video-hls-key",
        "video-hls-segment",
    ),
)
def test_hls_routes_are_explicitly_video_read_scoped(route_name: str) -> None:
    assert get_needed_role(route_name, "GET") == "video:read"
