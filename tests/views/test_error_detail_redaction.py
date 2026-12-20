"""API error responses must not echo internal exception text (issue #250).

Unexpected exceptions are logged server-side; the client only gets a generic
message with the same HTTP status as before.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from rest_framework import mixins, serializers, status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from endoreg_db.models import Center, Patient, PatientExamination
from endoreg_db.views.auth import keycloak
from endoreg_db.views.patient.patient import PatientViewSet

INTERNAL_DETAIL = "/var/lib/internal/db.sqlite: relation patient_secret is locked"


def _response_text(response: Response) -> str:
    return str(response.data)


class PatientViewSetErrorRedactionTests(TestCase):
    def _viewset(self, method: str) -> PatientViewSet:
        view = PatientViewSet()
        view.action_map = {}
        view.args = ()
        view.kwargs = {}
        view.request = view.initialize_request(
            APIRequestFactory().generic(method.upper(), "/api/patients/1/")
        )
        view.format_kwarg = None
        return view

    def test_update_failure_hides_exception_text(self) -> None:
        view = self._viewset("put")
        with (
            patch.object(
                mixins.UpdateModelMixin,
                "update",
                side_effect=RuntimeError(INTERNAL_DETAIL),
            ),
            self.assertLogs("endoreg_db.views.patient.patient", level="ERROR") as logs,
        ):
            response = view.update(view.request, pk=1)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn(INTERNAL_DETAIL, _response_text(response))
        self.assertIn(INTERNAL_DETAIL, "\n".join(logs.output))

    def test_update_keeps_field_validation_errors(self) -> None:
        view = self._viewset("put")
        field_errors = {"dob": ["Enter a valid date."]}
        with (
            patch.object(
                mixins.UpdateModelMixin,
                "update",
                side_effect=serializers.ValidationError(field_errors),
            ),
            self.assertRaises(serializers.ValidationError) as raised,
        ):
            view.update(view.request, pk=1)

        self.assertEqual(raised.exception.detail, field_errors)

    def test_create_keeps_django_field_errors(self) -> None:
        view = self._viewset("post")
        serializer = MagicMock()
        serializer.validated_data = {}
        serializer.save.side_effect = DjangoValidationError(
            {"dob": ["Enter a valid date."]}
        )

        with (
            patch("endoreg_db.views.patient.patient.assert_center_id_allowed"),
            self.assertRaises(serializers.ValidationError) as raised,
        ):
            view.perform_create(serializer)

        self.assertEqual(raised.exception.detail, {"dob": ["Enter a valid date."]})

    def test_create_keeps_permission_and_not_found_errors(self) -> None:
        for error in (DjangoPermissionDenied("no access"), Http404("missing")):
            with self.subTest(error=type(error).__name__):
                view = self._viewset("post")
                serializer = MagicMock()
                serializer.validated_data = {}
                serializer.save.side_effect = error

                with (
                    patch("endoreg_db.views.patient.patient.assert_center_id_allowed"),
                    self.assertRaises(type(error)),
                ):
                    view.perform_create(serializer)

    def test_create_failure_hides_exception_text(self) -> None:
        view = self._viewset("post")
        serializer = MagicMock()
        serializer.validated_data = {}
        serializer.save.side_effect = RuntimeError(INTERNAL_DETAIL)

        with (
            patch(
                "endoreg_db.views.patient.patient.assert_center_id_allowed",
            ),
            self.assertLogs("endoreg_db.views.patient.patient", level="ERROR"),
            self.assertRaises(serializers.ValidationError) as raised,
        ):
            view.perform_create(serializer)

        self.assertNotIn(INTERNAL_DETAIL, str(raised.exception.detail))


@override_settings(
    OIDC_OP_TOKEN_ENDPOINT="https://keycloak.invalid/token",
    OIDC_RP_CLIENT_ID="endoreg-test",
    OIDC_RP_CLIENT_SECRET="not-a-real-secret",
)
class KeycloakCallbackErrorRedactionTests(TestCase):
    def _request(self):
        return RequestFactory().get("/login/callback/", {"code": "abc"})

    def test_failed_token_exchange_does_not_echo_provider_body(self) -> None:
        provider_response = MagicMock(status_code=401, text=INTERNAL_DETAIL)
        with (
            patch.object(keycloak.requests, "post", return_value=provider_response),
            self.assertLogs("endoreg_db.views.auth.keycloak", level="WARNING"),
        ):
            response = keycloak.keycloak_callback(self._request())

        self.assertEqual(response.status_code, 500)
        self.assertNotIn(INTERNAL_DETAIL, response.content.decode())

    def test_request_exception_does_not_echo_exception_text(self) -> None:
        with (
            patch.object(
                keycloak.requests,
                "post",
                side_effect=requests.ConnectionError(INTERNAL_DETAIL),
            ),
            self.assertLogs("endoreg_db.views.auth.keycloak", level="ERROR"),
        ):
            response = keycloak.keycloak_callback(self._request())

        self.assertEqual(response.status_code, 500)
        self.assertNotIn(INTERNAL_DETAIL, response.content.decode())


class PatientExaminationGetByIdTests(TestCase):
    """PatientExamination.get_by_id returns one instance or None (issue #240)."""

    def test_returns_instance_or_none(self) -> None:
        center = Center.objects.create(name="get-by-id-center")
        patient = Patient.objects.create(center=center, patient_hash="get-by-id")
        examination = PatientExamination.objects.create(patient=patient)

        self.assertEqual(PatientExamination.get_by_id(examination.pk), examination)
        self.assertIsNone(PatientExamination.get_by_id(examination.pk + 1000))
