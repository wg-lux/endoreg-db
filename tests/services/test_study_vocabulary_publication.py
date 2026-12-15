"""Authenticated receiver tests use local DRF requests and database rows only."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from typing import Protocol, cast
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import AnonymousUser, Group, User
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from lx_dtypes.models.contracts.study_vocabulary import StudyOptionOverride
from rest_framework.test import APIClient

from endoreg_db.authz.middleware import LoginRequiredForAPIsMiddleware
from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.other.study import Study
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyReceipt,
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import StudyVocabularyPublication
from endoreg_db.services.studies.vocabulary import (
    effective_vocabulary_digest,
    host_study_vocabulary,
    metadata_with_source,
    owned_cohort_metadata,
    vocabulary_state,
)

REVIEWS = "/api/media/studies/vocabulary/conflicts/"
URL = "/api/media/studies/vocabulary/receive/"
REVISION = datetime(2026, 12, 14, tzinfo=UTC)


class _Groups(Protocol):
    def add(self, group: Group) -> None: ...


def _grant_write(user: User) -> None:
    cast(_Groups, getattr(user, "groups")).add(
        Group.objects.get_or_create(name="patient:write")[0]
    )


def _publisher(key: str) -> dict[str, str]:
    node = NetworkNode(node_key=key, display_name=key)
    secret = token_urlsafe()
    node.set_shared_secret(secret)
    node.save()
    return {
        "X-NETWORK-NODE-KEY": key,
        "X-NETWORK-NODE-SECRET": secret,
        "X-CLIENT-CERT-VERIFIED": "SUCCESS",
        "X-STUDY-VOCABULARY-VERIFIED": "SUCCESS",
    }


@pytest.fixture
def headers() -> Iterator[dict[str, str]]:
    with override_settings(
        LX_STUDY_VOCABULARY_PUBLISHERS=("publisher", "other"),
        ENDOREG_HUB_TRANSFER_REQUIRE_MTLS=True,
        ENDOREG_HUB_TRANSFER_MTLS_META_KEY="HTTP_X_CLIENT_CERT_VERIFIED",
        ENDOREG_HUB_TRANSFER_MTLS_META_VALUE="SUCCESS",
    ):
        yield _publisher("publisher")


def _publication(
    cohort_uuid: UUID,
    study_uuid: UUID | None = None,
    *,
    revision: datetime = REVISION,
    reset: bool = False,
    node: str = "publisher",
) -> StudyVocabularyPublication:
    vocabulary = (
        {}
        if reset
        else {
            "gender": [StudyOptionOverride(value="other", de="Weitere", en="Another")],
            "validation_tag": [
                StudyOptionOverride(value="audit", de="Prüfung", en="Audit")
            ],
        }
    )
    return StudyVocabularyPublication(
        source_node_key=node,
        cohort_uuid=cohort_uuid,
        study_uuid=study_uuid,
        revision=revision.isoformat(),
        vocabulary=vocabulary,
        effective_digest=effective_vocabulary_digest(vocabulary),
    )


def test_peer_activation_reset_and_replay(
    api_client: APIClient, headers: dict[str, str]
) -> None:
    owner = User.objects.create_user(username="local-owner", is_superuser=True)
    cohort = StudyCohort.objects.create(
        name="Owned cohort",
        hypothesis="Preserve the protocol",
        created_by=owner,
        study_metadata={"vocabulary": {"gender": [{"value": "other", "de": "Lokal"}]}},
    )
    original = cohort.study_metadata
    publication = _publication(cohort.definition_uuid)
    for expected in ("review", "review"):
        response = api_client.post(
            URL,
            publication.model_dump(mode="json"),
            format="json",
            secure=True,
            headers=headers,
        )
        assert response.status_code == 200, response.content
        assert response.json()["status"] == expected
        assert response.json()["digest"] == publication.digest
    receipt = StudyVocabularyReceipt.objects.get()
    assert receipt.validated_publication() == publication
    with pytest.raises(ValidationError):
        receipt.save()
    cohort.refresh_from_db()
    assert cohort.study_metadata == original
    assert (
        host_study_vocabulary(
            owned_cohort_metadata(owner.pk, cohort.pk).vocabulary
        ).label("gender", "other")
        == "Lokal"
    )
    api_client.force_authenticate(user=owner)
    (preview,) = api_client.get(REVIEWS).json()
    assert preview["cohort_id"] == cohort.pk
    (conflict,) = preview["conflicts"]
    assert conflict["reason"] == "label_changed" and conflict["can_apply"]
    request = {key: preview[key] for key in ("id", "digest", "snapshot_digest")}
    request["decisions"] = [
        {"group": "gender", "value": "other", "action": "map", "target": "other"}
    ]
    assert api_client.post(REVIEWS, request, format="json").status_code == 400
    request["dataset_mode"] = "in_place"
    # A different local value now needs review, even with the same incoming receipt.
    cohort.study_metadata = {
        "vocabulary": {"gender": [{"value": "other", "de": "Aktualisiert"}]}
    }
    cohort.save()
    assert api_client.post(REVIEWS, request, format="json").status_code == 409
    cohort.study_metadata = original
    cohort.save()
    (refreshed,) = api_client.get(REVIEWS).json()
    request["snapshot_digest"] = refreshed["snapshot_digest"]
    assert not StudyVocabularyResolution.objects.exists()
    unauthorized = User.objects.create_user(username="other-owner")
    _grant_write(unauthorized)
    api_client.force_authenticate(user=unauthorized)
    assert api_client.get(REVIEWS).json() == []
    assert api_client.post(REVIEWS, request, format="json").status_code == 403
    api_client.force_authenticate(user=owner)
    result = api_client.post(REVIEWS, request, format="json")
    assert result.status_code == 200, result.content
    assert result.json() == {"status": "applied"}
    assert api_client.post(REVIEWS, request, format="json").status_code == 409
    assert api_client.get(REVIEWS).json() == []
    resolution = StudyVocabularyResolution.objects.get()
    assert resolution.dataset_mode == "in_place" and resolution.actor == owner
    with pytest.raises(ValidationError):
        resolution.save()
    assert (
        owned_cohort_metadata(owner.pk, cohort.pk).vocabulary == publication.vocabulary
    )
    with pytest.raises(PermissionError):
        owned_cohort_metadata(owner.pk + 1, cohort.pk)
    api_client.force_authenticate(user=owner)
    response = api_client.get(
        "/api/media/studies/vocabulary/", {"cohort_id": cohort.pk}
    )
    assert b"Weitere" in response.content and b"Audit" in response.content
    assert b"Audit" not in api_client.get("/api/media/studies/vocabulary/").content
    assert host_study_vocabulary().label("gender", "other") != "Weitere"
    for other in (
        _publication(cohort.definition_uuid, revision=REVISION - timedelta(seconds=1)),
        _publication(cohort.definition_uuid, reset=True),
        _publication(cohort.definition_uuid, uuid4()),
    ):
        assert (
            api_client.post(
                URL,
                other.model_dump(mode="json"),
                format="json",
                secure=True,
                headers=headers,
            ).status_code
            == 409
        )
    other = _publication(
        cohort.definition_uuid, node="other", revision=REVISION + timedelta(days=1)
    )
    assert (
        api_client.post(
            URL,
            other.model_dump(mode="json"),
            format="json",
            secure=True,
            headers=_publisher("other"),
        ).status_code
        == 409
    )
    reset = _publication(
        cohort.definition_uuid, revision=REVISION + timedelta(seconds=1), reset=True
    )
    assert (
        api_client.post(
            URL,
            reset.model_dump(mode="json"),
            format="json",
            secure=True,
            headers=headers,
        ).status_code
        == 200
    )
    (reset_preview,) = api_client.get(REVIEWS).json()
    assert len(reset_preview["conflicts"]) == 2
    review = {key: reset_preview[key] for key in ("id", "digest", "snapshot_digest")}
    review["dataset_mode"] = "per_study"
    review["decisions"] = [{"group": "gender", "value": "other", "action": "reedit"}]
    assert api_client.post(REVIEWS, review, format="json").status_code == 400
    assert StudyVocabularyResolution.objects.count() == 1
    review["decisions"].append(
        {"group": "validation_tag", "value": "audit", "action": "reedit"}
    )
    result = api_client.post(REVIEWS, review, format="json")
    assert result.status_code == 200, result.content
    assert not owned_cohort_metadata(owner.pk, cohort.pk).vocabulary
    assert StudyVocabularyReceipt.objects.count() == 2


def test_pending_receipt_matches_only_shared_uuids(
    api_client: APIClient, headers: dict[str, str]
) -> None:
    peer = _publication(uuid4(), uuid4())
    for _ in range(2):
        response = api_client.post(
            URL,
            peer.model_dump(mode="json"),
            format="json",
            secure=True,
            headers=headers,
        )
        assert response.json()["status"] == "pending"
    assert not StudyCohort.objects.exists()
    owner = User.objects.create_user(username="local-owner")
    study = Study.objects.create(uuid=peer.study_uuid, name="Study", created_by=owner)
    cohort = StudyCohort.objects.create(
        name="Local", hypothesis="Local", created_by=owner, study=study
    )
    assert not metadata_with_source(cohort)[1]
    imported = StudyCohort.objects.create(
        name="Imported",
        hypothesis="Imported",
        created_by=owner,
        definition_uuid=peer.cohort_uuid,
    )
    assert not metadata_with_source(imported)[1]
    imported.study = study
    imported.save()
    metadata, published = metadata_with_source(imported)
    assert published and not metadata.vocabulary
    assert vocabulary_state(imported).conflicts
    _grant_write(owner)
    api_client.force_authenticate(user=owner)
    (preview,) = api_client.get(REVIEWS).json()
    request = {key: preview[key] for key in ("id", "digest", "snapshot_digest")}
    request["decisions"] = [{"group": "gender", "value": "other", "action": "reject"}]
    result = api_client.post(REVIEWS, request, format="json")
    assert result.status_code == 200, result.content
    assert result.json()["status"] == "rejected"
    effective = owned_cohort_metadata(owner.pk, imported.pk)
    assert not effective.vocabulary
    assert not metadata_with_source(imported)[1]
    response = api_client.post(
        URL, peer.model_dump(mode="json"), format="json", secure=True, headers=headers
    )
    assert response.json()["status"] == "rejected"
    assert api_client.get(REVIEWS).json() == []


def test_additive_publication_applies_immediately(
    api_client: APIClient, headers: dict[str, str]
) -> None:
    owner = User.objects.create_user(username="local-owner")
    cohort = StudyCohort.objects.create(
        created_by=owner, name="Study", hypothesis="Protocol"
    )
    initial = _publication(cohort.definition_uuid)
    vocabulary = {"validation_tag": initial.vocabulary["validation_tag"]}
    peer = initial.model_copy(
        update={
            "vocabulary": vocabulary,
            "effective_digest": effective_vocabulary_digest(vocabulary),
        }
    )
    for expected in ("applied", "unchanged"):
        response = api_client.post(
            URL,
            peer.model_dump(mode="json"),
            format="json",
            secure=True,
            headers=headers,
        )
        assert response.json()["status"] == expected
    assert owned_cohort_metadata(owner.pk, cohort.pk).vocabulary == vocabulary
    assert not StudyVocabularyResolution.objects.exists()

    update = _publication(cohort.definition_uuid, revision=REVISION + timedelta(days=1))
    response = api_client.post(
        URL, update.model_dump(mode="json"), format="json", secure=True, headers=headers
    )
    assert response.json()["status"] == "review"
    _grant_write(owner)
    api_client.force_authenticate(user=owner)
    (preview,) = api_client.get(REVIEWS).json()
    request = {key: preview[key] for key in ("id", "digest", "snapshot_digest")}
    request["decisions"] = [{"group": "gender", "value": "other", "action": "reject"}]
    result = api_client.post(REVIEWS, request, format="json")
    assert result.status_code == 200, result.content
    assert result.json()["status"] == "rejected"
    effective, managed = metadata_with_source(cohort)
    assert managed and effective.vocabulary == vocabulary


def test_fail_closed_before_persistence(
    api_client: APIClient, headers: dict[str, str]
) -> None:
    payload = _publication(uuid4()).model_dump(mode="json")
    assert (
        api_client.post(URL, payload, format="json", headers=headers).status_code == 403
    )
    for key in headers:
        invalid = {**headers, key: "wrong"}
        assert (
            api_client.post(
                URL, payload, format="json", secure=True, headers=invalid
            ).status_code
            == 403
        )
    for policy in (
        {"LX_STUDY_VOCABULARY_PUBLISHERS": ()},
        {"ENDOREG_HUB_TRANSFER_REQUIRE_MTLS": False},
    ):
        with override_settings(**policy):
            assert (
                api_client.post(
                    URL, payload, format="json", secure=True, headers=headers
                ).status_code
                == 403
            )
    for change, code in (
        ({"source_node_key": "other"}, 403),
        ({"patient_id": 1}, 400),
        ({"vocabulary": {"notes": [{"value": "note", "de": "Notiz"}]}}, 400),
        ({"cohort_uuid": 1}, 400),
        ({"effective_digest": "0" * 64}, 409),
        ({"revision": "2025-01-01"}, 400),
    ):
        assert (
            api_client.post(
                URL, {**payload, **change}, format="json", secure=True, headers=headers
            ).status_code
            == code
        )
    assert (
        api_client.post(
            URL,
            {"oversized": "a" * 1_048_576},
            format="json",
            secure=True,
            headers=headers,
        ).status_code
        == 413
    )
    NetworkNode.objects.update(is_active=False)
    assert (
        api_client.post(
            URL, payload, format="json", secure=True, headers=headers
        ).status_code
        == 403
    )
    assert not StudyVocabularyReceipt.objects.exists()


@pytest.mark.no_db
@pytest.mark.parametrize("prefix", ["/api", "/endoreg-api"])
def test_oidc_exempts_only_the_exact_peer_endpoint(prefix: str) -> None:
    gate = LoginRequiredForAPIsMiddleware(lambda request: HttpResponse(status=204))
    for suffix, status in (
        ("receive/", 204),
        ("receive/other", 302),
        ("publication/", 302),
        ("", 302),
    ):
        request = RequestFactory().post(f"{prefix}/media/studies/vocabulary/{suffix}")
        request.user = AnonymousUser()
        assert gate(request).status_code == status
