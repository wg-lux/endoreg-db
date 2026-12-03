"""Routes for manual media recovery quarantine."""

from django.db import transaction
from django.urls import path

from endoreg_db.views.media.recovery_quarantine import (
    RecoveryQuarantineListView,
    RecoveryQuarantinePurgeView,
)

quarantine_urlpatterns = [
    path(
        "media/storage/quarantine/",
        RecoveryQuarantineListView.as_view(),
        name="media-recovery-quarantine-list",
    ),
    path(
        "media/storage/quarantine/purge/",
        transaction.non_atomic_requests(RecoveryQuarantinePurgeView.as_view()),
        name="media-recovery-quarantine-purge",
    ),
]
