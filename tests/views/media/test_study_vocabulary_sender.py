"""No external connections. Forward one actual wire document through the local receiver."""

from io import BytesIO
from secrets import token_urlsafe
from typing import cast
from unittest.mock import patch

import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from urllib3.response import HTTPResponse

from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.schemas.study_vocabulary_publication import (
    StudyVocabularyPublication,
    StudyVocabularyPublicationResult,
)

URL = "/api/media/studies/vocabulary/publication/"
RECEIVE = "/api/media/studies/vocabulary/receive/"
PEERS = {"a": "https://a.example", "b": "https://b.example:8443"}
SECRET = token_urlsafe()


def credentials(*, source_node_key: str) -> tuple[tuple[str, str], str, str]:
    assert source_node_key == "source"
    return ("client.crt", "client.key"), "ca.crt", SECRET


def _reply(data: bytes, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.raw = HTTPResponse(body=BytesIO(data), preload_content=False)
    return response


@override_settings(
    LX_DTYPES_STUDY_PUBLICATION_SOURCE_NODE_KEY="source",
    LX_DTYPES_STUDY_PUBLICATION_TARGETS=PEERS,
    LX_DTYPES_STUDY_PUBLICATION_TRANSPORT=__name__ + ".credentials",
    LX_STUDY_VOCABULARY_PUBLISHERS=("source",),
    ENDOREG_HUB_TRANSFER_REQUIRE_MTLS=True,
    ENDOREG_HUB_TRANSFER_MTLS_META_KEY="HTTP_X_CLIENT_CERT_VERIFIED",
    ENDOREG_HUB_TRANSFER_MTLS_META_VALUE="SUCCESS",
)
class PublicationTests(TestCase):
    def setUp(self) -> None:
        self.api = APIClient()
        self.owner = User.objects.create_user(username="owner", is_superuser=True)
        self.api.force_authenticate(self.owner)
        self.cohort = StudyCohort.objects.create(
            name="Never transmit",
            hypothesis="Local study notes",
            created_by=self.owner,
            study_metadata={
                "vocabulary": {"gender": [{"value": "other", "de": "Weitere"}]}
            },
        )
        self.source = NetworkNode.objects.create(
            node_key="source", display_name="Origin"
        )
        self.a = NetworkNode.objects.create(
            node_key="a", display_name="A", base_url=PEERS["a"] + "/api/"
        )
        self.b = NetworkNode.objects.create(
            node_key="b", display_name="B", base_url=PEERS["b"]
        )
        self.untrusted = NetworkNode.objects.create(
            node_key="c", display_name="C", base_url="https://c.example"
        )

    def test_only_owners_with_deployment_privilege_can_publish(self) -> None:
        with patch.object(requests.Session, "post") as send:
            for admin, expected in [(False, 403), (True, 404)]:
                self.api.force_authenticate(
                    User.objects.create_user(
                        username=f"user-{admin}", is_staff=True, is_superuser=admin
                    )
                )
                assert self.api.get(URL).status_code == (200 if admin else 403)
                assert (
                    self.api.post(
                        URL, {"cohort_id": self.cohort.pk}, format="json"
                    ).status_code
                    == expected
                )
            send.assert_not_called()

    def test_invalid_or_ineligible_targets_never_dispatch(self) -> None:
        assert self.api.get(URL).json() == {
            "targets": [{"id": self.a.pk, "name": "A"}, {"id": self.b.pk, "name": "B"}]
        }
        with patch.object(requests.Session, "post") as send:
            for ids in (
                None,
                [],
                [True],
                [self.a.pk, self.a.pk],
                [self.source.pk],
                [self.a.pk, self.untrusted.pk],
            ):
                body = {"cohort_id": self.cohort.pk, "target_ids": ids}
                assert self.api.post(URL, body, format="json").status_code == 400
            for address in (
                "http://a.example",
                "https://other.example",
                "https://a.example/override",
                "https://a.example?query",
                "https://credentials@a.example",
            ):
                self.a.base_url = address
                self.a.save()
                assert (
                    self.api.post(
                        URL, {"cohort_id": self.cohort.pk}, format="json"
                    ).status_code
                    == 503
                )
            send.assert_not_called()

    def test_credential_failure_cannot_downgrade(self) -> None:
        with (
            patch.object(requests.Session, "post") as send,
            patch(
                "endoreg_db.services.studies.vocabulary_sender.import_string"
            ) as loader,
        ):
            loader.return_value.return_value = (None, True, SECRET)
            assert (
                self.api.post(
                    URL, {"cohort_id": self.cohort.pk}, format="json"
                ).status_code
                == 503
            )
            send.assert_not_called()

    def test_wire_round_trip_uses_stored_vocabulary_and_blocks_relay(self) -> None:
        self.source.set_shared_secret(SECRET)
        self.source.save()

        def forward(
            session: requests.Session, url: str, **kwargs: object
        ) -> requests.Response:
            assert url == PEERS["a"] + RECEIVE
            assert not session.trust_env and kwargs["allow_redirects"] is False
            assert (
                kwargs["cert"] == ("client.crt", "client.key")
                and kwargs["verify"] == "ca.crt"
            )
            assert kwargs["timeout"] == (3, 8)
            data = cast(bytes, kwargs["data"])
            publication = StudyVocabularyPublication.model_validate_json(data)
            assert publication.cohort_uuid == self.cohort.definition_uuid
            assert publication.vocabulary["gender"][0].de == "Weitere"
            assert (
                b"Never transmit" not in data
                and b"Local study notes" not in data
                and SECRET.encode() not in data
            )
            headers = cast(dict[str, str], kwargs["headers"])
            # Simulate the recipient's different existing label in this loopback test.
            self.cohort.study_metadata = {}
            self.cohort.save()
            result = APIClient().post(
                RECEIVE,
                data=data,
                content_type=headers["Content-Type"],
                secure=True,
                HTTP_X_NETWORK_NODE_KEY=headers["X-Network-Node-Key"],
                HTTP_X_NETWORK_NODE_SECRET=headers["X-Network-Node-Secret"],
                HTTP_X_CLIENT_CERT_VERIFIED="SUCCESS",
                HTTP_X_STUDY_VOCABULARY_VERIFIED="SUCCESS",
            )
            assert result.status_code == 200
            return _reply(result.content)

        with patch.object(requests.Session, "post", new=forward):
            body = {"cohort_id": self.cohort.pk, "target_ids": [self.a.pk]}
            result = self.api.post(URL, body, format="json")
            assert result.status_code == 200
            assert result.json()["results"] == [
                {"id": self.a.pk, "name": "A", "status": "review"}
            ]
            assert self.api.post(URL, body, format="json").status_code == 400

    def test_all_targets_get_identical_reset_and_independent_verified_outcomes(
        self,
    ) -> None:
        self.cohort.study_metadata = {}
        self.cohort.save()

        def deliver(
            session: requests.Session, url: str, **kwargs: object
        ) -> requests.Response:
            publication = StudyVocabularyPublication.model_validate_json(
                cast(bytes, kwargs["data"])
            )
            assert not publication.vocabulary
            if url == PEERS["b"] + RECEIVE:
                raise requests.Timeout()
            receipt = StudyVocabularyPublicationResult(
                status="pending",
                digest=publication.digest,
                cohort_uuid=publication.cohort_uuid,
                revision=publication.revision,
            )
            return _reply(receipt.model_dump_json().encode())

        with patch.object(requests.Session, "post", new=deliver):
            result = self.api.post(URL, {"cohort_id": self.cohort.pk}, format="json")
            assert [row["status"] for row in result.json()["results"]] == [
                "pending",
                "unreachable",
            ]

        def incorrect(
            session: requests.Session, url: str, **kwargs: object
        ) -> requests.Response:
            if url == PEERS["b"] + RECEIVE:
                return _reply(b" " * 16385)
            publication = StudyVocabularyPublication.model_validate_json(
                cast(bytes, kwargs["data"])
            )
            receipt = StudyVocabularyPublicationResult(
                status="applied",
                digest="0" * 64,
                cohort_uuid=publication.cohort_uuid,
                revision=publication.revision,
            )
            return _reply(receipt.model_dump_json().encode())

        with patch.object(requests.Session, "post", new=incorrect):
            result = self.api.post(URL, {"cohort_id": self.cohort.pk}, format="json")
            assert [row["status"] for row in result.json()["results"]] == [
                "failed",
                "failed",
            ]
