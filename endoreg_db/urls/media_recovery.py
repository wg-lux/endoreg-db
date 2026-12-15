"""Media recovery endpoints. Callers may supply IDs, never filesystem paths."""

from django.urls import URLPattern, path

from endoreg_db.urls.media_recovery_quarantine import quarantine_urlpatterns
from endoreg_db.views.media.recovery_notice import (
    dismiss_recovery_notice,
    recovery_display_label,
)

from endoreg_db.views.media.recovery import (
    RecoveryRunApplyView,
    RecoveryRunCancelView,
    RecoveryRunDecisionsView,
    RecoveryRunDetailView,
    RecoveryRunListView,
)

recovery_urlpatterns: list[URLPattern] = [
    *quarantine_urlpatterns,
    path(
        "media/videos/<int:video_id>/recovery-notice/dismiss/",
        dismiss_recovery_notice,
        name="media-recovery-dismiss-notice",
    ),
    path(
        "media/videos/<int:video_id>/recovery-display-label/",
        recovery_display_label,
        name="media-recovery-display-label",
    ),
    path(
        "media/recovery/runs/",
        RecoveryRunListView.as_view(),
        name="media-recovery-run-list",
    ),
    path(
        "media/recovery/runs/<uuid:run_id>/",
        RecoveryRunDetailView.as_view(),
        name="media-recovery-run-detail",
    ),
    path(
        "media/recovery/runs/<uuid:run_id>/decisions/",
        RecoveryRunDecisionsView.as_view(),
        name="media-recovery-run-decisions",
    ),
    path(
        "media/recovery/runs/<uuid:run_id>/apply/",
        RecoveryRunApplyView.as_view(),
        name="media-recovery-run-apply",
    ),
    path(
        "media/recovery/runs/<uuid:run_id>/cancel/",
        RecoveryRunCancelView.as_view(),
        name="media-recovery-run-cancel",
    ),
]
