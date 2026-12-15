from __future__ import annotations

from datetime import date, datetime, time
from io import StringIO
import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from endoreg_db.models import (
    Center,
    Examination,
    Label,
    LabelVideoSegment,
    Patient,
    PatientExamination,
    SensitiveMeta,
    VideoFile,
)
from endoreg_db.models.state.audit_ledger import AuditLedger
from endoreg_db.services.audit.integrity import (
    refresh_audit_ledger_integrity_status,
)


class StatsEndpointTests(TestCase):
    def setUp(self):
        suffix = uuid4().hex[:8]
        self.center = Center.objects.create(name=f"stats-center-{suffix}")
        self.patient = Patient.objects.create(
            first_name="Stats",
            last_name="Patient",
            center=self.center,
            patient_hash=f"stats-patient-{uuid4().hex}",
        )
        self.examination = Examination.objects.create(name=f"stats-exam-{suffix}")
        self.patient_examination = PatientExamination.objects.create(
            patient=self.patient,
            examination=self.examination,
            date_start=date(2026, 1, 1),
            hash=f"stats-pe-{uuid4().hex}",
        )
        self.sensitive_meta = SensitiveMeta.objects.create(
            patient_first_name="Stats",
            patient_last_name="Patient",
            patient_dob=timezone.make_aware(datetime(1990, 1, 1, 0, 0)),
            examination_date=date(2026, 1, 1),
            examination_time=time(9, 0),
            center=self.center,
            pseudo_patient=self.patient,
            pseudo_examination=self.patient_examination,
        )
        self.video = VideoFile.objects.create(
            center=self.center,
            patient=self.patient,
            examination=self.patient_examination,
            sensitive_meta=self.sensitive_meta,
            raw_video_hash=f"stats-video-{uuid4().hex}",
            original_file_name="stats.mp4",
        )
        label = Label.objects.create(name=f"stats-label-{suffix}")
        LabelVideoSegment.objects.create(
            video_file=self.video,
            label=label,
            start_frame_number=1,
            end_frame_number=2,
        )

    def test_examination_stats_endpoint(self):
        response = self.client.get("/api/examinations/stats/")
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["status"] == "success"
        assert "total_examinations" in payload
        assert "total_patient_examinations" in payload
        assert "recent_examinations" in payload

    def test_video_segment_stats_endpoints(self):
        for path in ["/api/video-segment/stats/", "/api/video-segments/stats/"]:
            response = self.client.get(path)
            assert response.status_code == 200, response.content
            payload = response.json()
            assert payload["status"] == "success"
            assert "total_segments" in payload
            assert "total_videos" in payload
            assert "label_distribution" in payload

    def test_sensitive_meta_stats_endpoint(self):
        response = self.client.get("/api/video/sensitivemeta/stats/")
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["status"] == "success"
        assert "total_sensitive_meta" in payload
        assert "verified_meta" in payload

    def test_general_stats_endpoint(self):
        response = self.client.get("/api/stats/")
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["status"] == "success"
        assert "overview" in payload
        assert "system_status" in payload
        assert set(payload["system_status"]["audit_ledger_integrity"]) == {
            "status",
            "verified",
            "checked_at",
            "source",
        }

    def test_audit_ledger_integrity_endpoint_returns_stored_status(self):
        output = StringIO()
        call_command(
            "refresh_audit_ledger_integrity",
            "--once",
            "--fail-on-non-verified",
            stdout=output,
        )
        observation = json.loads(output.getvalue())

        with patch(
            "endoreg_db.models.state.audit_ledger.AuditLedger.verify_snapshot",
            side_effect=AssertionError("request path must not verify full chain"),
        ):
            response = self.client.get("/api/audit-ledger/integrity/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["status"] == "verified"
        assert payload["verified"] is True
        assert payload["source"] == "database"
        assert payload["checked_at"] == observation["checked_at"]
        assert set(payload) == {"status", "verified", "checked_at", "source"}
        assert "no-store" in response["Cache-Control"]

    def test_audit_ledger_integrity_endpoint_is_read_only_and_requires_auth_in_production(
        self,
    ):
        with patch("endoreg_db.utils.permissions.is_debug_mode", return_value=False):
            get_response = self.client.get("/api/audit-ledger/integrity/")
            post_response = self.client.post(
                "/api/audit-ledger/integrity/",
                data={},
                content_type="application/json",
            )

            assert get_response.status_code == 403
            assert post_response.status_code == 403

            user = User.objects.create_user(username="audit-status-reader")
            self.client.force_login(user)
            authenticated_post = self.client.post(
                "/api/audit-ledger/integrity/",
                data={},
                content_type="application/json",
            )

        assert authenticated_post.status_code == 405

    def test_audit_ledger_integrity_refresh_detects_tampering(self):
        first = AuditLedger.append_identity_commit(
            object_type="SensitiveMeta",
            object_pk="stats-1",
            data={"payload_hash": "first", "examination_hash": "exam-1"},
        )
        assert first is not None

        clean_status = refresh_audit_ledger_integrity_status()
        assert clean_status["status"] == "verified"
        assert clean_status["verified"] is True

        AuditLedger.objects.filter(pk=first.pk).update(
            data={"payload_hash": "tampered", "examination_hash": "exam-1"}
        )

        tampered_status = refresh_audit_ledger_integrity_status()
        assert tampered_status["status"] == "failed"
        assert tampered_status["verified"] is False

        response = self.client.get("/api/audit-ledger/integrity/")
        assert response.status_code == 200, response.content
        assert response.json()["status"] == "failed"
