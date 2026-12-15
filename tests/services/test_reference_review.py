"""Exercise the blocked catalogue command, admin review and rollback boundary."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from lx_dtypes.terminology.terminology_loader import hydrate_shipped_terminology
from rest_framework.exceptions import PermissionDenied

from endoreg_db.models.other.gender import Gender
from endoreg_db.models.other.reference_review import ReferenceReview
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.services.reference_data.migration_review import (
    global_reviews,
    resolve_global,
)
from endoreg_db.services.studies.vocabulary_publication import VocabularyConflict

pytestmark = pytest.mark.django_db


def _blocked(*, dry_run: bool) -> None:
    with pytest.raises(CommandError, match="reconciliation has conflicts"):
        call_command(
            "load_gender_data", dry_run=dry_run, verify=True, stdout=StringIO()
        )


@pytest.fixture
def admin() -> User:
    hydrate_shipped_terminology()
    Gender.objects.create(name="other", abbreviation="local")
    return User.objects.create_user(username="catalogue-reviewer", is_superuser=True)


def _review(actor: User) -> dict[str, object]:
    _blocked(dry_run=False)
    (row,) = global_reviews(actor)
    return {key: row[key] for key in ("id", "digest", "snapshot_digest")}


def test_only_failed_write_queues_and_rejection_is_durable(admin: User) -> None:
    _blocked(dry_run=True)
    assert not ReferenceReview.objects.exists()
    payload = _review(admin)
    _blocked(dry_run=False)
    assert ReferenceReview.objects.count() == 1
    user = User.objects.create_user(username="other-reviewer")
    assert not global_reviews(user)
    reject = {
        **payload,
        "decisions": [{"group": "gender", "value": "other", "action": "reject"}],
    }
    with pytest.raises(PermissionDenied):
        resolve_global(user, reject)
    assert resolve_global(admin, reject) == {"status": "rejected"}
    with pytest.raises(VocabularyConflict):
        resolve_global(admin, reject)
    _blocked(dry_run=False)
    assert not global_reviews(admin)
    assert Gender.objects.get(name="other").abbreviation == "local"


def test_recheck_targets_staleness_and_rollback(admin: User) -> None:
    review = _review(admin)
    decision = {"group": "gender", "value": "other", "action": "map", "target": "other"}
    command = {**review, "dataset_mode": "in_place", "decisions": [decision]}
    with pytest.raises(ValueError, match="replacement"):
        resolve_global(
            admin, {**command, "decisions": [{**decision, "target": "unregistered"}]}
        )
    Gender.objects.filter(name="other").update(abbreviation="changed")
    with pytest.raises(VocabularyConflict):
        resolve_global(admin, command)
    command.update(_review(admin))
    with (
        patch(
            "endoreg_db.services.studies.vocabulary_datasets.apply_dataset_mode",
            side_effect=ValueError("changed dataset"),
        ),
        pytest.raises(ValueError, match="changed dataset"),
    ):
        resolve_global(admin, command)
    assert not StudyVocabularyResolution.objects.exists()
    assert Gender.objects.get(name="other").abbreviation == "changed"
    assert resolve_global(admin, command) == {"status": "applied"}
    assert Gender.objects.get(name="other").abbreviation == "x"
    assert not global_reviews(admin)
    call_command("load_gender_data", verify=True, stdout=StringIO())
