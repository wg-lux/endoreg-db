# tests/views/report/test_patient_examination_report_ninja_api.py

from __future__ import annotations

import json
import hashlib
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypedDict, cast
from collections.abc import Iterator
from unittest.mock import Mock

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone
from lx_dtypes.models.contracts.dtypes_record_persistence import (
    parse_dtypes_record_persistence_payload,
)
from lx_dtypes.models.contracts.patient_examination_report import (
    ReportExportFrameDetailData,
    ReportPersistedArtifactsData,
    SegmentFrameSelectorResponseData,
    validate_segment_selection_map,
)
from lx_dtypes.models.interface.KnowledgeBaseResolver import (
    clear_knowledge_base_resolver_caches,
)
from lx_dtypes.terminology import terminology_loader
from lx_dtypes.terminology.terminology_service import TerminologyService

from endoreg_db.models import (
    Center,
    Examination,
    ExaminationIndication,
    Finding,
    FindingIntervention,
    Frame,
    InformationSource,
    LabelVideoSegment,
    Patient,
    PatientExamination,
    PatientExaminationIndication,
    PatientExaminationReport,
    PatientFinding,
    RawPdfFile,
    SensitiveMeta,
    VideoFile,
    VideoState,
)
from endoreg_db.models.administration.person.user.portal_user_information import (
    PortalUserInfo,
)
from endoreg_db.utils.file_operations import atomic_write_file, safe_rmtree
from endoreg_db.utils.paths import protected_media_root
from endoreg_db.services.reports.runtime_validation import ReportRuntimeValidationError
from endoreg_db.services.reports.persistence import save_report_submission
from endoreg_db.services.studies.cohort import (
    StudyCohortFilters,
    build_study_cohort_payload,
)
from endoreg_db.services.media.state import update_media_state
from tests.helpers.media_states import create_media_state

REPORT_API_MODULE = "endoreg_db.views.patient_report.patient_examination_report"
API_PREFIX = "/api/patient-examination-reports"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("report_status", "expected_version", "expected_status"),
    [
        ("draft", 1, 204),
        ("draft", 2, 409),
        ("final", 1, 409),
    ],
)
def test_delete_report_draft_contract(
    center_scoped_client: Client,
    patient_examination: PatientExamination,
    report_status: str,
    expected_version: int,
    expected_status: int,
) -> None:
    report = PatientExaminationReport.objects.create(
        patient_examination=patient_examination,
        template_name="delete-contract",
        status=report_status,
    )
    response = center_scoped_client.delete(
        f"{API_PREFIX}/{report.pk}?expected_version={expected_version}"
    )
    assert response.status_code == expected_status, response.content
    assert PatientExaminationReport.objects.filter(pk=report.pk).exists() == (
        expected_status != 204
    )


@pytest.mark.django_db
def test_patient_report_listing_and_deletion_obey_center_scope(
    center_scoped_client: Client,
    patient_examination: PatientExamination,
) -> None:
    first = PatientExaminationReport.objects.create(
        patient_examination=patient_examination, template_name="first"
    )
    second_examination = PatientExamination.objects.create(
        patient=patient_examination.patient
    )
    second = PatientExaminationReport.objects.create(
        patient_examination=second_examination, template_name="second"
    )
    other_patient = Patient.objects.create(
        patient_hash=f"other-report-{uuid.uuid4().hex}"
    )
    other_exam = PatientExamination.objects.create(patient=other_patient)
    other = PatientExaminationReport.objects.create(
        patient_examination=other_exam, template_name="other"
    )
    assert patient_examination.patient_id is not None
    response = center_scoped_client.get(
        f"{API_PREFIX}/", {"patient_id": patient_examination.patient_id}
    )
    assert response.status_code == 200, response.content
    assert {item["id"] for item in response.json()} == {first.pk, second.pk}
    assert (
        center_scoped_client.get(
            f"{API_PREFIX}/", {"patient_id": other_patient.pk}
        ).json()
        == []
    )
    assert (
        center_scoped_client.delete(
            f"{API_PREFIX}/{other.pk}?expected_version=1"
        ).status_code
        == 404
    )
    assert PatientExaminationReport.objects.filter(pk=other.pk).exists()


@pytest.mark.django_db
def test_report_read_uses_own_snapshot_and_legacy_null(
    logged_in_client: Client,
    patient_examination: PatientExamination,
) -> None:
    report = PatientExaminationReport.objects.create(
        patient_examination=patient_examination, template_name="legacy"
    )
    patient_examination.dtypes_record_updated_at = timezone.now()
    patient_examination.save()
    legacy = logged_in_client.get(f"{API_PREFIX}/{report.pk}").json()
    assert legacy["dtypes_record"] is None
    assert legacy["dtypes_record_updated_at"] is None
    report.dtypes_record = {}
    report.save()
    saved = logged_in_client.get(f"{API_PREFIX}/{report.pk}").json()
    assert saved["dtypes_record"] == {}
    assert saved["dtypes_record_updated_at"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query", ["", "?expected_version=0", "?expected_version=invalid"]
)
def test_draft_deletion_requires_valid_version(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    query: str,
) -> None:
    report = PatientExaminationReport.objects.create(
        patient_examination=patient_examination, template_name="version-required"
    )
    response = logged_in_client.delete(f"{API_PREFIX}/{report.pk}{query}")
    assert response.status_code == 422, response.content
    assert PatientExaminationReport.objects.filter(pk=report.pk).exists()


@pytest.mark.django_db
def test_anonymous_cannot_delete_report_draft(
    client: Client,
    patient_examination: PatientExamination,
) -> None:
    report = PatientExaminationReport.objects.create(
        patient_examination=patient_examination, template_name="authenticated-only"
    )
    response = client.delete(f"{API_PREFIX}/{report.pk}?expected_version=1")
    assert response.status_code in {401, 403, 404}
    assert PatientExaminationReport.objects.filter(pk=report.pk).exists()


@pytest.mark.django_db
def test_two_polyps_keep_resection_and_segment_identity_through_report_and_cohort(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    packaged_registry: Path,
) -> None:
    # The pinned examination terminology resolves German finding names.
    del packaged_registry
    examination = cast(PatientExamination, selector_context.patient_examination)
    finding_type = Finding.objects.create(name="study_two_polyps")
    assert examination.examination is not None
    examination.examination.findings.add(finding_type)
    cold = FindingIntervention.objects.create(name="study_cold_resection")
    hot = FindingIntervention.objects.create(name="study_hot_resection")
    finding_type.finding_interventions.add(cold, hot)
    first_uuid, second_uuid = uuid.uuid4(), uuid.uuid4()
    result = save_report_submission(
        patient_examination_id=examination.pk,
        template_name="segment_frame_selection",
        user=selector_context.user,
        findings=[
            {
                "finding_id": finding_type.pk,
                "instance_id": str(first_uuid),
                "interventions": [{"intervention_id": cold.pk}],
            },
            {
                "finding_id": finding_type.pk,
                "instance_id": str(second_uuid),
                "interventions": [{"intervention_id": hot.pk}],
            },
        ],
    )
    first = PatientFinding.objects.get(instance_id=first_uuid)
    second = PatientFinding.objects.get(instance_id=second_uuid)
    segment = cast(LabelVideoSegment, selector_context.segment)
    # A segment may contain both lesions; the report selection must remain explicit.
    segment.patient_findings.add(first, second)
    choices_response = logged_in_client.get(
        _selector_url(examination.pk, report_id=result.report.pk)
    )
    assert choices_response.status_code == 200, choices_response.content
    choices_data = cast(SegmentFrameSelectorResponseData, choices_response.json())
    choices_item = _get_segment_item(choices_data, segment_id=segment.pk)
    assert choices_item["attached_finding"] is None
    assert {
        item["patient_finding_id"] for item in choices_item.get("attached_findings", [])
    } == {first.pk, second.pk}
    response = logged_in_client.patch(
        _selector_url(examination.pk, report_id=result.report.pk),
        data=_json_body(
            {
                "patient_examination_id": examination.pk,
                "report_id": result.report.pk,
                "segment_id": segment.pk,
                "patient_finding_id": second.pk,
                "frame_number": 15,
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    data = cast(SegmentFrameSelectorResponseData, response.json())
    attached = _get_segment_item(data, segment_id=segment.pk)["attached_finding"]
    assert attached is not None and attached["patient_finding_id"] == second.pk
    save_report_submission(
        patient_examination_id=examination.pk,
        report_id=result.report.pk,
        template_name="segment_frame_selection",
        user=selector_context.user,
        editor_payload={"report_segment_frame_selections": {}},
    )
    reloaded = logged_in_client.get(
        _selector_url(examination.pk, report_id=result.report.pk)
    )
    assert reloaded.status_code == 200, reloaded.content
    reloaded_data = cast(SegmentFrameSelectorResponseData, reloaded.json())
    assert (
        _get_segment_item(reloaded_data, segment_id=segment.pk)["attached_finding"]
        == attached
    )
    assert (
        _get_segment_item(reloaded_data, segment_id=segment.pk)["selection_meta"][
            "selection_source"
        ]
        == "set"
    )
    video = cast(VideoFile, selector_context.video)
    content = b"cohort-video-test-fixture"
    video.processed_file.save(
        "study.mp4", SimpleUploadedFile("study.mp4", content), save=False
    )
    video.state = create_media_state(
        VideoState,
        anonymization_validated=True,
        processed_file_sha256=hashlib.sha256(content).hexdigest(),
    )
    video.save(update_fields=["processed_file", "state"])
    # Publication invalidates readiness; review belongs after the file change.
    update_media_state(
        video.state,
        changes={
            "anonymization_validated": True,
            "processed_file_sha256": hashlib.sha256(content).hexdigest(),
        },
    )
    cohort = build_study_cohort_payload(StudyCohortFilters())
    findings = cohort["cases"][0]["examinations"][0]["findings"]
    by_id = {row["patient_finding_id"]: row for row in findings}
    assert set(by_id) == {first.pk, second.pk}
    assert by_id[first.pk]["interventions"][0]["intervention_id"] == cold.pk
    assert by_id[second.pk]["interventions"][0]["intervention_id"] == hot.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "invalid_selection", ["ambiguous", "foreign", "inactive", "wrong_type"]
)
def test_selector_rejects_invalid_finding_identity_without_mutations(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    invalid_selection: str,
) -> None:
    examination = cast(PatientExamination, selector_context.patient_examination)
    finding_type = Finding.objects.create(name="selector_polyp")
    first = PatientFinding.objects.create(
        patient_examination=examination, finding=finding_type
    )
    second = PatientFinding.objects.create(
        patient_examination=examination, finding=finding_type
    )
    payload: dict[str, object] = {
        "patient_examination_id": examination.pk,
        "segment_id": selector_context.segment.pk,
        "finding_id": finding_type.pk,
        "frame_number": 15,
    }
    if invalid_selection != "ambiguous":
        payload["patient_finding_id"] = second.pk
        if invalid_selection == "foreign":
            second.patient_examination = PatientExamination.objects.create(
                patient=examination.patient
            )
            second.save(update_fields=["patient_examination"])
        elif invalid_selection == "inactive":
            second.is_active = False
            second.save(update_fields=["is_active"])
        else:
            payload["finding_id"] = Finding.objects.create(
                name="other_selector_type"
            ).pk
    before = PatientExaminationReport.objects.count()
    response = logged_in_client.patch(
        _selector_url(examination.pk),
        data=_json_body(payload),
        content_type="application/json",
    )
    assert response.status_code == 409, response.content
    assert PatientExaminationReport.objects.count() == before
    assert not LabelVideoSegment.objects.filter(
        patient_findings__in=[first, second]
    ).exists()


from tests.helpers.report_validation import (
    successful_runtime_validation as _successful_runtime_validation,
)
from tests.helpers.video_timeline import constant_rate_video_metadata


class _ReportHeaderPayload(TypedDict):
    patient_label: str
    patient_birth_date: str


class _ReportBlockPayload(TypedDict, total=False):
    type: str
    text: str
    image_paths: list[str]
    captions: list[str]


class _RenderPdfPayload(TypedDict):
    header: _ReportHeaderPayload
    blocks: list[_ReportBlockPayload]


class _MakeReportResponse(TypedDict):
    report: dict[str, Any]
    warnings: list[str]
    included_frame_count: int
    included_frames: list[ReportExportFrameDetailData]
    persisted_report_artifact_id: int | None
    persisted_pdf_artifact_id: int | None
    persisted_artifacts: ReportPersistedArtifactsData | None


@pytest.fixture
def staff_user(db: Any) -> User:
    return User.objects.create_user(
        username=f"report-staff-{uuid.uuid4().hex}",
        password="pw",
        is_staff=True,
    )


@pytest.fixture
def logged_in_client(client: Client, staff_user: User) -> Client:
    client.force_login(staff_user)
    return client


@pytest.fixture
def report_center(db: Any) -> Center:
    return Center.objects.create(name=f"Report Center {uuid.uuid4().hex}")


@pytest.fixture
def center_scoped_client(client: Client, report_center: Center) -> Client:
    user = User.objects.create_user(
        username=f"center-report-user-{uuid.uuid4().hex}",
        password="pw",
    )
    portal_info, _ = PortalUserInfo.objects.get_or_create(user=user)
    portal_info.centers.add(report_center)
    client.force_login(user)
    return client


@pytest.fixture
def report_patient(report_center: Center) -> Patient:
    return Patient.objects.create(
        first_name="Pseudo",
        last_name="Patient",
        center=report_center,
        is_real_person=False,
        patient_hash=f"report-patient-{uuid.uuid4().hex}",
    )


@pytest.fixture
def report_examination(db: Any) -> Examination:
    return Examination.objects.create(name=f"report_exam_{uuid.uuid4().hex}")


@pytest.fixture
def patient_examination(
    report_patient: Patient,
    report_examination: Examination,
) -> PatientExamination:
    return PatientExamination.objects.create(
        patient=report_patient,
        examination=report_examination,
        knowledge_base_module="star_upper_gi",
        knowledge_base_version="0.1.2",
        date_start="2026-02-24",
        hash=f"report-pe-{uuid.uuid4().hex}",
    )


def _set_segment_reviewed(segment: LabelVideoSegment, reviewed: bool = True) -> None:
    state, _ = segment.get_or_create_state()
    state.is_validated = reviewed
    state.save(update_fields=["is_validated"])


@pytest.fixture
def selector_context(
    staff_user: User,
    report_center: Center,
    report_patient: Patient,
    patient_examination: PatientExamination,
) -> SimpleNamespace:
    video = VideoFile.objects.create(
        state=create_media_state(
            VideoState, anonymized=True, anonymization_validated=True
        ),
        center=report_center,
        raw_video_hash=f"selector-video-{uuid.uuid4().hex}",
        examination=patient_examination,
        patient=report_patient,
        fps=25.0,
        frame_count=100,
        meta=constant_rate_video_metadata(fps_num=25, frame_count=100),
        original_file_name="selector.mp4",
    )
    segment = LabelVideoSegment.objects.create(
        video_file=video,
        start_frame_number=10,
        end_frame_number=20,
    )
    _set_segment_reviewed(segment)
    for frame_number in [10, 12, 15, 17, 20]:
        Frame.objects.create(
            video=video,
            frame_number=frame_number,
            relative_path=f"frame_{frame_number:04d}.jpg",
            timestamp=frame_number / 25.0,
            is_extracted=True,
        )

    return SimpleNamespace(
        user=staff_user,
        center=report_center,
        patient=report_patient,
        patient_examination=patient_examination,
        video=video,
        segment=segment,
    )


@pytest.fixture
def export_context(
    staff_user: User,
    report_center: Center,
    report_patient: Patient,
    patient_examination: PatientExamination,
) -> Iterator[SimpleNamespace]:
    video = VideoFile.objects.create(
        state=create_media_state(
            VideoState, anonymized=True, anonymization_validated=True
        ),
        center=report_center,
        raw_video_hash=f"export-report-video-{uuid.uuid4().hex}",
        examination=patient_examination,
        patient=report_patient,
        fps=25.0,
        frame_count=100,
        meta=constant_rate_video_metadata(fps_num=25, frame_count=100),
        original_file_name="export-report.mp4",
    )

    frame_dir = protected_media_root() / f"pytest_report_export_{uuid.uuid4().hex}"
    video.frame_dir = str(frame_dir)
    video.save(update_fields=["frame_dir"])

    prediction_source = InformationSource.objects.create(
        name=f"prediction-{uuid.uuid4().hex}"
    )
    segment = LabelVideoSegment.objects.create(
        video_file=video,
        source=prediction_source,
        start_frame_number=10,
        end_frame_number=20,
    )
    _set_segment_reviewed(segment)
    frame = Frame.objects.create(
        video=video,
        frame_number=12,
        relative_path="frame_0000012.jpg",
        timestamp=0.48,
        is_extracted=True,
    )
    atomic_write_file(
        destination=frame.file_path,
        content=[b"fake frame bytes"],
    )

    report = PatientExaminationReport.objects.create(
        patient_examination=patient_examination,
        template_name="star_upper_gi_main",
        knowledge_base_module="star_upper_gi",
        knowledge_base_version="0.1.2",
        title="Exportable report",
        status=PatientExaminationReport.Status.DRAFT,
        rendered_text="AI prediction based report text.",
        editor_payload={
            "report_segment_frame_selections": {
                str(segment.pk): {
                    "segment_id": segment.pk,
                    "video_id": video.pk,
                    "frame_id": frame.pk,
                    "frame_number": frame.frame_number,
                }
            }
        },
        created_by=staff_user,
        updated_by=staff_user,
    )

    ctx = SimpleNamespace(
        user=staff_user,
        center=report_center,
        patient=report_patient,
        patient_examination=patient_examination,
        video=video,
        frame_dir=frame_dir,
        prediction_source=prediction_source,
        segment=segment,
        frame=frame,
        report=report,
    )

    try:
        yield ctx
    finally:
        safe_rmtree(frame_dir, missing_ok=True)


def _selector_url(
    patient_examination_id: int,
    *,
    report_id: int | None = None,
) -> str:
    url = (
        f"{API_PREFIX}/segment-frame-selector"
        f"?patient_examination_id={patient_examination_id}"
    )
    if report_id is not None:
        url += f"&report_id={report_id}"
    return url


def _get_segment_item(
    payload: SegmentFrameSelectorResponseData,
    *,
    segment_id: int,
) -> dict[str, Any]:
    items = payload.get("results", [])
    assert items, "Expected at least one segment in selector response"
    return cast(
        dict[str, Any],
        next(item for item in items if item["segment_id"] == segment_id),
    )


def _json_body(payload: dict[str, Any]) -> str:
    return json.dumps(payload)


@pytest.mark.django_db
def test_history_context_requires_patient_examination_id(
    logged_in_client: Client,
) -> None:
    resp = logged_in_client.get(f"{API_PREFIX}/history-context")

    # Ninja validation errors are usually 422, unless you installed a custom handler.
    assert resp.status_code == 422
    assert "patient_examination_id" in str(resp.json())


@pytest.mark.django_db
def test_history_context_rejects_non_integer_patient_examination_id(
    logged_in_client: Client,
) -> None:
    resp = logged_in_client.get(
        f"{API_PREFIX}/history-context?patient_examination_id=abc"
    )

    assert resp.status_code == 422
    assert "patient_examination_id" in str(resp.json())


@pytest.mark.django_db
def test_history_context_returns_payload(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    api_module = importlib.import_module(REPORT_API_MODULE)

    def fake_history_context(
        patient_examination_arg: PatientExamination,
        *,
        limit: int,
    ) -> dict[str, Any]:
        return {
            "previous_examinations": [],
            "limit": limit,
            "patient_examination_id": int(cast(Any, patient_examination_arg).pk),
        }

    monkeypatch.setattr(
        api_module,
        "get_patient_examination_history_context",
        fake_history_context,
    )

    resp = logged_in_client.get(
        f"{API_PREFIX}/history-context"
        f"?patient_examination_id={patient_examination.pk}&limit=7"
    )

    assert resp.status_code == 200, resp.content
    data = resp.json()
    assert data["previous_examinations"] == []
    assert data["limit"] == 7
    assert data["patient_examination_id"] == patient_examination.pk


@pytest.mark.django_db
def test_save_submission_returns_history_and_warnings(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    api_module = importlib.import_module(REPORT_API_MODULE)

    fake_report = PatientExaminationReport.objects.create(
        patient_examination=patient_examination,
        template_name="t",
        status=PatientExaminationReport.Status.DRAFT,
        editor_payload={},
        patient_context_snapshot={},
        history_context_snapshot={},
        rendered_text="",
    )

    def fake_save_report_submission(**kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            report=fake_report,
            created=True,
            warnings=["nag"],
            history_context={"previous_examinations": []},
            persisted_dtypes_record=None,
            persisted_dtypes_record_updated_at=None,
            persisted_report_artifact_id=None,
            persisted_pdf_artifact_id=None,
        )

    monkeypatch.setattr(
        api_module,
        "save_report_submission",
        fake_save_report_submission,
    )

    resp = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "t",
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "status": "draft",
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 201, resp.content
    data = resp.json()

    assert data["created"] is True
    assert data["history_context"] == {"previous_examinations": []}
    assert data["warnings"] == ["nag"]
    assert data["persisted_dtypes_record"] is None
    assert data["persisted_dtypes_record_updated_at"] is None
    assert data["persisted_report_artifact_id"] is None
    assert data["persisted_pdf_artifact_id"] is None
    assert data["persisted_artifacts"] is None
    assert data["report"]["id"] == fake_report.pk


@pytest.mark.django_db
def test_text_only_report_preserves_study_observations_until_explicit_clear(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    finding = Finding.objects.create(name="structured_study_finding")
    indication = ExaminationIndication.objects.create(
        name="structured_study_indication"
    )
    examination = patient_examination.examination_safe
    examination.findings.add(finding)
    examination.indications.add(indication)
    observation = PatientFinding.objects.create(
        patient_examination=patient_examination, finding=finding
    )
    PatientExaminationIndication.objects.create(
        patient_examination=patient_examination, examination_indication=indication
    )
    submission = {
        "patient_examination_id": patient_examination.pk,
        "template_name": "star_upper_gi_main",
        "knowledge_base_module": "star_upper_gi",
        "knowledge_base_version": "0.1.2",
        "rendered_text": "Updated report text",
    }
    response = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=submission,
        content_type="application/json",
    )

    assert response.status_code == 201, response.content
    first_data = response.json()
    first = PatientExaminationReport.objects.get(pk=first_data["report"]["id"])
    assert first.dtypes_record
    patient_examination.refresh_from_db()
    assert first.dtypes_record == patient_examination.dtypes_record
    assert first.dtypes_record == first_data["persisted_dtypes_record"]
    snapshot = parse_dtypes_record_persistence_payload(first.dtypes_record)
    assert [item.finding for item in snapshot.patient_findings] == [finding.name]
    assert [item.indication for item in snapshot.patient_indications] == [
        indication.name
    ]
    filters = StudyCohortFilters(finding=finding.name)
    scope = PatientExamination.objects.filter(pk=patient_examination.pk)
    cohort = build_study_cohort_payload(
        filters, case_scope=scope, include_without_media=True
    )
    assert [row["patient_examination_id"] for row in cohort["cases"]] == [
        patient_examination.pk
    ]

    response = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data={**submission, "findings": [], "indications": []},
        content_type="application/json",
    )

    assert response.status_code == 201, response.content
    current = response.json()["persisted_dtypes_record"]
    assert current["patient_findings"] == []
    assert current["patient_indications"] == []
    observation.refresh_from_db()
    assert not observation.is_active
    assert not build_study_cohort_payload(
        filters, case_scope=scope, include_without_media=True
    )["cases"]
    first.refresh_from_db()
    assert first.dtypes_record == first_data["persisted_dtypes_record"]


@pytest.mark.django_db
def test_save_submission_rejects_invalid_payload(
    logged_in_client: Client,
) -> None:
    resp = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": 0,
                "template_name": "",
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 422
    body = resp.json()
    assert "patient_examination_id" in str(body)
    assert "template_name" in str(body)


@pytest.mark.django_db
def test_save_submission_maps_unregistered_knowledge_base_to_422(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    response = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "unknown_template",
                "knowledge_base_module": "unknown_module",
                "knowledge_base_version": "9.9.9",
                "status": "draft",
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 422, response.content
    assert "not registered" in str(response.json())
    assert PatientExaminationReport.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("registry_failure", ["missing", "malformed", "unreadable"])
def test_save_submission_maps_registry_deployment_failures_to_503(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry_failure: str,
) -> None:
    registry_path = tmp_path / "deployment_registry.json"
    if registry_failure == "malformed":
        atomic_write_file(
            destination=registry_path,
            content=(b"{not-json",),
            required_bytes=9,
        )
    elif registry_failure == "unreadable":
        registry_path.mkdir()

    service = TerminologyService(registry_path=registry_path)
    monkeypatch.setattr(terminology_loader, "get_terminology_service", lambda: service)
    clear_knowledge_base_resolver_caches()
    try:
        response = logged_in_client.post(
            f"{API_PREFIX}/save-submission",
            data=_json_body(
                {
                    "patient_examination_id": patient_examination.pk,
                    "template_name": "star_upper_gi_main",
                    "knowledge_base_module": "star_upper_gi",
                    "knowledge_base_version": "0.1.2",
                    "status": "draft",
                }
            ),
            content_type="application/json",
        )
    finally:
        clear_knowledge_base_resolver_caches()

    assert response.status_code == 503, response.content
    assert response.json()["detail"] == (
        "The configured knowledge-base registry is unavailable."
    )
    assert PatientExaminationReport.objects.count() == 0


@pytest.mark.django_db
def test_create_report_minimal_payload(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    resp = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "star_upper_gi_main",
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "status": "draft",
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 201, resp.content
    data = resp.json()

    report = PatientExaminationReport.objects.get(pk=data["report"]["id"])
    assert int(cast(Any, report).patient_examination_id) == patient_examination.pk
    assert report.template_name == "star_upper_gi_main"
    assert report.status == PatientExaminationReport.Status.DRAFT
    assert report.version == 1
    assert report.is_active is True


@pytest.mark.django_db
def test_explicit_frontend_identity_migrates_examination_and_report(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    monkeypatch: pytest.MonkeyPatch,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    patient_examination.knowledge_base_module = "report_template_examples"
    patient_examination.knowledge_base_version = "0.1.0"
    patient_examination.save(
        update_fields=["knowledge_base_module", "knowledge_base_version"]
    )
    monkeypatch.setattr(
        "endoreg_db.services.reports.persistence.validate_final_report_submission",
        _successful_runtime_validation,
    )
    persist_artifacts = Mock(return_value=(None, None))
    monkeypatch.setattr(
        "endoreg_db.services.reports.persistence.persist_report_pdf_artifact",
        persist_artifacts,
    )
    resp = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "star_upper_gi_main",
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "title": "Initial Finalized Draft",
                "status": "final",
                "editor_payload": {"sections": [{"id": "findings"}]},
                "rendered_text": "Rendered report text",
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 201, resp.content
    data = resp.json()

    report = PatientExaminationReport.objects.get(pk=data["report"]["id"])
    assert report.status == PatientExaminationReport.Status.FINAL
    assert report.title == "Initial Finalized Draft"
    assert report.language == "de"
    assert report.knowledge_base_module == "star_upper_gi"
    assert report.knowledge_base_version == "0.1.2"
    assert report.editor_payload == {
        "sections": [{"id": "findings"}],
        "report_language": "de",
    }
    assert data["report"]["language"] == "de"
    assert data["report"]["knowledge_base_module"] == "star_upper_gi"
    assert data["report"]["knowledge_base_version"] == "0.1.2"
    patient_examination.refresh_from_db()
    assert patient_examination.knowledge_base_module == "star_upper_gi"
    assert patient_examination.knowledge_base_version == "0.1.2"
    assert report.rendered_text == "Rendered report text"
    persist_artifacts.assert_called_once()
    assert data["history_context"]["previous_examinations"] == []


@pytest.mark.django_db
def test_final_submission_returns_422_and_rolls_back_failed_template_validation(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    monkeypatch: pytest.MonkeyPatch,
    packaged_registry: Path,
) -> None:
    del packaged_registry

    def fail_validation(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise ReportRuntimeValidationError(
            {
                "ok": False,
                "issues": [
                    {"code": "required_finding_missing", "message": "Befund fehlt."}
                ],
            }
        )

    monkeypatch.setattr(
        "endoreg_db.services.reports.persistence.validate_final_report_submission",
        fail_validation,
    )

    response = logged_in_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "star_upper_gi_main",
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "status": "final",
                "rendered_text": "Unvollständiger Befund",
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 422
    assert "required_finding_missing" in str(response.json())
    assert PatientExaminationReport.objects.count() == 0


@pytest.mark.django_db
def test_segment_frame_selector_get_auto_creates_draft_report(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    resp = logged_in_client.get(_selector_url(selector_context.patient_examination.pk))

    assert resp.status_code == 200, resp.content
    data = cast(SegmentFrameSelectorResponseData, resp.json())

    assert data["patient_examination_id"] == selector_context.patient_examination.pk
    assert data["auto_created_report"] is True
    assert data["storage_key"] == "report_segment_frame_selections"
    assert data["count"] >= 1

    report_id = data["report_id"]
    report = PatientExaminationReport.objects.get(pk=report_id)
    assert report.status == PatientExaminationReport.Status.DRAFT
    assert report.template_name == "segment_frame_selection"
    assert "report_segment_frame_selections" in (report.editor_payload or {})

    item = _get_segment_item(data, segment_id=selector_context.segment.pk)
    assert item["segment_id"] == selector_context.segment.pk
    assert (
        item["controls"]["step_backward_5_frame_number"]
        >= selector_context.segment.start_frame_number
    )
    assert (
        item["controls"]["step_forward_5_frame_number"]
        <= selector_context.segment.end_frame_number
    )


@pytest.mark.django_db
def test_segment_frame_selector_includes_video_segments_by_shared_sensitive_meta(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    sensitive_meta = SensitiveMeta.objects.create(center=selector_context.center)

    RawPdfFile.objects.create(
        pdf_hash=f"selector-pdf-{uuid.uuid4().hex}",
        center=selector_context.center,
        patient=selector_context.patient,
        examination=selector_context.patient_examination,
        sensitive_meta=sensitive_meta,
    )

    linked_by_meta_video = VideoFile.objects.create(
        state=create_media_state(
            VideoState, anonymized=True, anonymization_validated=True
        ),
        center=selector_context.center,
        raw_video_hash=f"selector-shared-meta-video-{uuid.uuid4().hex}",
        patient=selector_context.patient,
        sensitive_meta=sensitive_meta,
        fps=25.0,
        frame_count=100,
        meta=constant_rate_video_metadata(fps_num=25, frame_count=100),
        original_file_name="selector-shared-meta.mp4",
    )

    linked_by_meta_segment = LabelVideoSegment.objects.create(
        video_file=linked_by_meta_video,
        start_frame_number=30,
        end_frame_number=40,
    )
    _set_segment_reviewed(linked_by_meta_segment)

    Frame.objects.create(
        video=linked_by_meta_video,
        frame_number=35,
        relative_path="frame_0035.jpg",
        timestamp=1.4,
        is_extracted=True,
    )

    resp = logged_in_client.get(_selector_url(selector_context.patient_examination.pk))

    assert resp.status_code == 200, resp.content
    data = cast(SegmentFrameSelectorResponseData, resp.json())

    segment_ids = {item["segment_id"] for item in data["results"]}
    assert selector_context.segment.pk in segment_ids
    assert linked_by_meta_segment.pk in segment_ids

    patch_resp = logged_in_client.patch(
        _selector_url(
            selector_context.patient_examination.pk,
            report_id=data["report_id"],
        ),
        data=_json_body(
            {
                "patient_examination_id": selector_context.patient_examination.pk,
                "report_id": data["report_id"],
                "segment_id": linked_by_meta_segment.pk,
                "frame_number": 35,
            }
        ),
        content_type="application/json",
    )

    assert patch_resp.status_code == 200, patch_resp.content
    patch_data = cast(SegmentFrameSelectorResponseData, patch_resp.json())

    shared_item = _get_segment_item(
        patch_data,
        segment_id=linked_by_meta_segment.pk,
    )
    assert shared_item["selected_frame_number"] == 35


@pytest.mark.django_db
def test_segment_frame_selector_patch_random_step_set_and_clear(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    first = logged_in_client.get(_selector_url(selector_context.patient_examination.pk))
    assert first.status_code == 200, first.content

    first_data = cast(SegmentFrameSelectorResponseData, first.json())
    report_id = first_data["report_id"]
    segment_id = selector_context.segment.pk
    patient_examination_id = selector_context.patient_examination.pk

    # A frame edit must not adopt an imported report with unknown clinical authorship.
    PatientExaminationReport.objects.filter(pk=report_id).update(updated_by=None)
    original = PatientExaminationReport.objects.get(pk=report_id)
    resp_random = logged_in_client.patch(
        _selector_url(patient_examination_id, report_id=report_id),
        data=_json_body(
            {
                "patient_examination_id": patient_examination_id,
                "report_id": report_id,
                "segment_id": segment_id,
                "action": "random",
            }
        ),
        content_type="application/json",
    )

    assert resp_random.status_code == 200, resp_random.content
    random_data = cast(SegmentFrameSelectorResponseData, resp_random.json())
    random_item = _get_segment_item(random_data, segment_id=segment_id)
    random_selected = cast(int, random_item["selected_frame_number"])

    assert selector_context.segment.start_frame_number <= random_selected
    assert random_selected <= selector_context.segment.end_frame_number

    resp_step = logged_in_client.patch(
        _selector_url(patient_examination_id, report_id=report_id),
        data=_json_body(
            {
                "patient_examination_id": patient_examination_id,
                "report_id": report_id,
                "segment_id": segment_id,
                "action": "step",
                "step": 5,
            }
        ),
        content_type="application/json",
    )

    assert resp_step.status_code == 200, resp_step.content
    step_data = cast(SegmentFrameSelectorResponseData, resp_step.json())
    step_item = _get_segment_item(step_data, segment_id=segment_id)
    step_selected = step_item["selected_frame_number"]

    assert step_selected == min(
        selector_context.segment.end_frame_number,
        random_selected + 5,
    )

    resp_set = logged_in_client.patch(
        _selector_url(patient_examination_id, report_id=report_id),
        data=_json_body(
            {
                "patient_examination_id": patient_examination_id,
                "report_id": report_id,
                "segment_id": segment_id,
                "action": "set",
                "frame_number": 17,
            }
        ),
        content_type="application/json",
    )

    assert resp_set.status_code == 200, resp_set.content
    set_data = cast(SegmentFrameSelectorResponseData, resp_set.json())
    set_item = _get_segment_item(set_data, segment_id=segment_id)

    assert set_item["selected_frame_number"] == 17
    assert set_item["selected_frame"] is not None
    assert set_item["selected_frame"]["frame_number"] == 17

    report = PatientExaminationReport.objects.get(pk=report_id)
    payload = cast(dict[str, Any], report.editor_payload or {})
    stored = cast(
        dict[str, dict[str, Any]],
        payload.get("report_segment_frame_selections", {}),
    )

    assert str(segment_id) in stored
    assert stored[str(segment_id)]["frame_number"] == 17

    resp_clear = logged_in_client.patch(
        _selector_url(patient_examination_id, report_id=report_id),
        data=_json_body(
            {
                "patient_examination_id": patient_examination_id,
                "report_id": report_id,
                "segment_id": segment_id,
                "action": "clear",
            }
        ),
        content_type="application/json",
    )

    assert resp_clear.status_code == 200, resp_clear.content

    report.refresh_from_db()
    payload_after_clear = cast(dict[str, Any], report.editor_payload or {})
    stored_after_clear = cast(
        dict[str, dict[str, Any]],
        payload_after_clear.get("report_segment_frame_selections", {}),
    )

    assert report.updated_by_id == original.updated_by_id
    assert report.version == original.version + 4
    assert str(segment_id) not in stored_after_clear


@pytest.mark.django_db
def test_report_selector_withholds_unreviewed_prediction_segments(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    segment = cast(LabelVideoSegment, selector_context.segment)
    prediction, _ = InformationSource.objects.get_or_create(name="prediction")
    segment.source = prediction
    segment.save(update_fields=["source"])
    _set_segment_reviewed(segment, False)
    examination_id = selector_context.patient_examination.pk

    response = logged_in_client.get(_selector_url(examination_id))
    assert response.status_code == 200, response.content
    assert response.json()["results"] == []
    response = logged_in_client.patch(
        _selector_url(examination_id),
        data=_json_body(
            {
                "patient_examination_id": examination_id,
                "segment_id": segment.pk,
                "frame_number": 15,
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 404, response.content


@pytest.mark.django_db
def test_segment_frame_selector_patch_rejects_unknown_segment(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    first = logged_in_client.get(_selector_url(selector_context.patient_examination.pk))
    assert first.status_code == 200, first.content
    report_id = first.json()["report_id"]

    resp = logged_in_client.patch(
        _selector_url(selector_context.patient_examination.pk, report_id=report_id),
        data=_json_body(
            {
                "patient_examination_id": selector_context.patient_examination.pk,
                "report_id": report_id,
                "segment_id": 999999999,
                "frame_number": 17,
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 404
    assert "Segment not found" in str(resp.json())


@pytest.mark.django_db
def test_make_report_returns_404_when_no_report_exists(
    logged_in_client: Client,
    patient_examination: PatientExamination,
) -> None:
    resp = logged_in_client.post(
        f"{API_PREFIX}/make-report",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "patient": {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "dob": "1815-12-10",
                },
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 404
    assert "No report found" in str(resp.json())


@pytest.mark.django_db
@pytest.mark.parametrize(
    "selection_mode", ["default", "preferred", "multiple", "empty"]
)
def test_make_report_renders_selected_prediction_frame_with_patient_identity(
    logged_in_client: Client,
    export_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    selection_mode: str,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    from endoreg_db.services.reports import pdf_renderer as renderer_module
    from endoreg_db.utils.frame_stream import EncodedFrameSample

    export_context.video.state = create_media_state(
        VideoState, anonymized=True, anonymization_validated=True
    )
    export_context.video.save(update_fields=["state"])
    if selection_mode == "default":
        finding = PatientFinding.objects.create(
            patient_examination=export_context.patient_examination,
            finding=Finding.objects.create(name="linked_pdf_finding"),
        )
        link = logged_in_client.patch(
            f"{API_PREFIX}/segment-frame-selector",
            data=_json_body(
                {
                    "patient_examination_id": export_context.patient_examination.pk,
                    "report_id": export_context.report.pk,
                    "segment_id": export_context.segment.pk,
                    "frame_number": export_context.frame.frame_number,
                    "patient_finding_id": finding.pk,
                }
            ),
            content_type="application/json",
        )
        assert link.status_code == 200, link.content
        export_context.report.refresh_from_db()
    clicked_frame = Frame.objects.create(
        video=export_context.video, frame_number=0, timestamp=0.0, is_extracted=False
    )
    selected_frames = {
        "default": [export_context.frame],
        "preferred": [clicked_frame],
        "multiple": [clicked_frame, export_context.frame],
        "empty": [],
    }[selection_mode]
    selected_payload = [
        {
            "video_id": export_context.video.pk,
            "frame_number": frame.frame_number,
            "timestamp": frame.timestamp,
        }
        for frame in selected_frames
    ]
    selection_request = (
        {"preferred_frame": selected_payload[0]}
        if selection_mode == "preferred"
        else {"selected_frames": selected_payload}
        if selection_mode in {"multiple", "empty"}
        else {}
    )
    decoded: list[int] = []

    def decode(frame: Frame) -> EncodedFrameSample:
        assert frame.video.pk == export_context.video.pk
        selected = selected_frames[len(decoded)]
        assert frame.pk == selected.pk
        decoded.append(frame.frame_number)
        return EncodedFrameSample(
            frame_number=frame.frame_number,
            timestamp=selected.timestamp,
            content_type="image/jpeg",
            image_bytes=b"jpeg",
        )

    monkeypatch.setattr(
        "endoreg_db.services.reports.frame_export.read_processed_frame_jpeg", decode
    )
    temporary_paths: list[Path] = []

    captured_payload: _RenderPdfPayload = {
        "header": {"patient_label": "", "patient_birth_date": ""},
        "blocks": [],
    }

    def fake_render_pdf(
        payload: _RenderPdfPayload,
        *,
        output_path: Path,
        timeout_seconds: int = 20,
    ) -> Path:
        captured_payload.update(payload)
        for block in payload["blocks"]:
            for image_path in block.get("image_paths", []):
                path = Path(image_path)
                assert path.read_bytes() == b"jpeg"
                assert path.stat().st_mode & 0o777 == 0o600
                temporary_paths.append(path)
        atomic_write_file(
            destination=output_path,
            content=[b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"],
        )
        return output_path

    monkeypatch.setattr(
        renderer_module,
        "render_pdf_with_rust_renderer",
        fake_render_pdf,
    )
    monkeypatch.setattr(
        "endoreg_db.views.patient_report.patient_examination_report.validate_final_report_submission",
        _successful_runtime_validation,
    )

    original_version = export_context.report.version
    resp = logged_in_client.post(
        f"{API_PREFIX}/make-report",
        data=_json_body(
            {
                "patient_examination_id": export_context.patient_examination.pk,
                "report_id": export_context.report.pk,
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                **selection_request,
                "patient": {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "dob": "1815-12-10",
                },
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 200, resp.content
    data = cast(_MakeReportResponse, resp.json())

    export_context.report.refresh_from_db()

    assert export_context.report.version == original_version + 1
    assert export_context.report.status == PatientExaminationReport.Status.FINAL
    assert data["included_frame_count"] == len(selected_frames)
    assert data["persisted_pdf_artifact_id"]
    assert data["persisted_artifacts"] is not None
    assert data["persisted_artifacts"]["pdf_view_url"]
    assert RawPdfFile.objects.filter(pk=data["persisted_pdf_artifact_id"]).exists()

    assert captured_payload["header"]["patient_label"] == "Ada Lovelace"
    assert captured_payload["header"]["patient_birth_date"] == "1815-12-10"

    if not selected_frames:
        assert not decoded
        assert not any(
            block.get("type") == "image_grid" for block in captured_payload["blocks"]
        )
        return

    image_grid = next(
        block
        for block in captured_payload["blocks"]
        if block.get("type") == "image_grid"
    )
    image_paths = image_grid.get("image_paths")
    captions = image_grid.get("captions")
    first_block_text = captured_payload["blocks"][0].get("text", "")

    assert image_paths == [str(path) for path in temporary_paths]
    assert temporary_paths and all(not path.exists() for path in temporary_paths)
    assert decoded == [frame.frame_number for frame in selected_frames]
    assert captions is not None
    assert f"Bild {selected_frames[0].frame_number}" in captions[0]
    if selection_mode == "default":
        assert "linked_pdf_finding" in captions[0]
    assert "AI prediction based report text." in first_block_text


@pytest.mark.django_db
def test_make_report_rejects_invalid_patient_identity(
    logged_in_client: Client,
    export_context: SimpleNamespace,
) -> None:
    resp = logged_in_client.post(
        f"{API_PREFIX}/make-report",
        data=_json_body(
            {
                "patient_examination_id": export_context.patient_examination.pk,
                "report_id": export_context.report.pk,
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "patient": {
                    "first_name": "",
                    "last_name": "Lovelace",
                    "dob": "1815-12-10",
                },
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 422
    assert "first_name" in str(resp.json())


@pytest.mark.django_db
def test_report_list_requires_scope_for_non_privileged_user(
    client: Client,
    patient_examination: PatientExamination,
) -> None:
    user = User.objects.create_user(
        username=f"nonpriv-report-user-{uuid.uuid4().hex}",
        password="pw",
        is_staff=False,
        is_superuser=False,
    )
    client.force_login(user)

    PatientExaminationReport.objects.create(
        patient_examination=patient_examination,
        template_name="star_upper_gi_main",
        status=PatientExaminationReport.Status.DRAFT,
    )

    resp = client.get(f"{API_PREFIX}/")

    assert resp.status_code == 200, resp.content
    assert resp.json() == []


@pytest.mark.django_db
@pytest.mark.parametrize("own_center", [True, False])
def test_reporting_history_enforces_nonstaff_center_scope(
    center_scoped_client: Client,
    report_patient: Patient,
    patient_examination: PatientExamination,
    own_center: bool,
) -> None:
    if not own_center:
        report_patient.center = Center.objects.create(name="foreign-report-center")
        report_patient.save(update_fields=["center"])

    response = center_scoped_client.get(
        f"{API_PREFIX}/history-context",
        {"patient_examination_id": patient_examination.pk},
    )

    assert response.status_code == (200 if own_center else 403), response.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "center_selection", ["foreign_id", "foreign_name", "null", "empty"]
)
def test_scoped_report_submission_rejects_center_reassignment_without_writes(
    center_scoped_client: Client,
    report_patient: Patient,
    report_center: Center,
    patient_examination: PatientExamination,
    packaged_registry: Path,
    center_selection: str,
) -> None:
    del packaged_registry
    foreign_center = Center.objects.create(name="foreign-submission-center")
    center_values: dict[str, int | str | None] = {
        "foreign_id": foreign_center.pk,
        "foreign_name": foreign_center.name,
        "null": None,
        "empty": "",
    }
    original_record = patient_examination.dtypes_record
    original_name = report_patient.first_name

    response = center_scoped_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "star_upper_gi_main",
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "patient_data": {
                    "first_name": "Must Roll Back",
                    "center": center_values[center_selection],
                },
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 422, response.content
    assert "cannot change" in str(response.json())
    report_patient.refresh_from_db()
    patient_examination.refresh_from_db()
    assert report_patient.center_id == report_center.pk
    assert report_patient.first_name == original_name
    assert patient_examination.dtypes_record == original_record
    assert PatientExaminationReport.objects.count() == 0


@pytest.mark.django_db
def test_scoped_report_submission_cannot_modify_foreign_examination(
    center_scoped_client: Client,
    report_patient: Patient,
    patient_examination: PatientExamination,
) -> None:
    foreign_center = Center.objects.create(name="foreign-write-center")
    report_patient.center = foreign_center
    report_patient.save(update_fields=["center"])
    original_name = report_patient.first_name

    response = center_scoped_client.post(
        f"{API_PREFIX}/save-submission",
        data=_json_body(
            {
                "patient_examination_id": patient_examination.pk,
                "template_name": "star_upper_gi_main",
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "patient_data": {"first_name": "Must Not Write"},
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 403, response.content
    report_patient.refresh_from_db()
    assert report_patient.first_name == original_name
    assert report_patient.center_id == foreign_center.pk
    assert PatientExaminationReport.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("invalid", ["timestamp", "foreign_video"])
def test_report_export_rejects_stale_or_foreign_frame(
    logged_in_client: Client,
    export_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    monkeypatch.setattr(
        f"{REPORT_API_MODULE}.validate_final_report_submission",
        _successful_runtime_validation,
    )

    def unexpected_decode(*args: object, **kwargs: object) -> None:
        pytest.fail("Invalid selection must not decode media")

    monkeypatch.setattr(
        "endoreg_db.services.reports.frame_export.read_processed_frame_jpeg",
        unexpected_decode,
    )
    selected_video = export_context.video
    if invalid == "foreign_video":
        selected_video = VideoFile.objects.create(
            center=export_context.video.center,
            original_file_name="foreign-examination.mp4",
        )
        Frame.objects.create(
            video=selected_video, frame_number=12, timestamp=99.0, is_extracted=False
        )
    response = logged_in_client.post(
        f"{API_PREFIX}/make-report",
        data=_json_body(
            {
                "patient_examination_id": export_context.patient_examination.pk,
                "report_id": export_context.report.pk,
                "knowledge_base_module": "star_upper_gi",
                "knowledge_base_version": "0.1.2",
                "patient": {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "dob": "1815-12-10",
                },
                "selected_frames": [
                    {
                        "video_id": selected_video.pk,
                        "frame_number": 12,
                        "timestamp": 99.0,
                    }
                ],
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == (409 if invalid == "timestamp" else 404), (
        response.content
    )
    export_context.report.refresh_from_db()
    assert export_context.report.status != PatientExaminationReport.Status.FINAL


@pytest.mark.django_db
def test_report_frame_candidates_filter_labels_and_paginate_without_extracting(
    logged_in_client: Client,
    export_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.models import ImageClassificationAnnotation, Label

    export_context.video.state = create_media_state(
        VideoState, anonymized=True, anonymization_validated=True
    )
    export_context.video.save(update_fields=["state"])
    zero = Frame.objects.create(
        video=export_context.video, frame_number=0, timestamp=0.0, is_extracted=False
    )
    label, _ = Label.objects.get_or_create(name="report_selection_test")
    ImageClassificationAnnotation.objects.create(frame=zero, label=label, value=True)
    ImageClassificationAnnotation.objects.create(
        frame=export_context.frame, label=label, value=False
    )

    def unexpected_decode(*args: object, **kwargs: object) -> None:
        pytest.fail("Browsing frame identities must not decode media")

    monkeypatch.setattr(
        "endoreg_db.services.reports.frame_export.read_processed_frame_jpeg",
        unexpected_decode,
    )
    url = f"{API_PREFIX}/frame-candidates"
    params = {
        "patient_examination_id": export_context.patient_examination.pk,
        "limit": 1,
    }
    response = logged_in_client.get(url, params)
    assert response.status_code == 200, response.content
    assert response.json()["frames"][0]["frame_number"] == 0
    assert response.json()["next_offset"] == 1
    filtered = logged_in_client.get(url, {**params, "label": label.name})
    assert filtered.status_code == 200, filtered.content
    assert [frame["frame_number"] for frame in filtered.json()["frames"]] == [0]
    assert filtered.json()["next_offset"] is None
    assert label.name in filtered.json()["labels"]
    zero.refresh_from_db()
    assert not zero.is_extracted


@pytest.mark.parametrize(
    "frames", [[], [{"video_id": 7, "frame_number": 0, "timestamp": 0.0}]]
)
def test_export_schema_preserves_explicit_frame_selection(
    frames: list[dict[str, int | float]],
) -> None:
    from endoreg_db.serializers.report.patient_examination_report import (
        PatientExaminationReportMakeReportSchema,
    )

    schema = PatientExaminationReportMakeReportSchema.model_validate(
        {
            "patient_examination_id": 7,
            "knowledge_base_module": "reporting",
            "knowledge_base_version": "1.2.3",
            "patient": {
                "first_name": "Ada",
                "last_name": "Lovelace",
                "dob": "1815-12-10",
            },
            "selected_frames": frames,
        }
    )
    assert schema.to_contract_data().get("selected_frames") == frames


@pytest.mark.django_db
@pytest.mark.parametrize("human_positive", [True, False])
def test_auto_selection_uses_canonical_report_and_preserves_existing_choice(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    human_positive: bool,
) -> None:
    from endoreg_db.models import ImageClassificationAnnotation, Label

    video = cast(VideoFile, selector_context.video)
    video.state = create_media_state(
        VideoState, anonymized=True, anonymization_validated=True
    )
    video.save(update_fields=["state"])
    label, _ = Label.objects.get_or_create(name="auto-report-selection")
    human, _ = InformationSource.objects.get_or_create(name="human_annotation")
    prediction, _ = InformationSource.objects.get_or_create(name="prediction")
    for number, source, value in [(12, prediction, True), (17, human, human_positive)]:
        ImageClassificationAnnotation.objects.create(
            frame=Frame.objects.get(video=video, frame_number=number),
            label=label,
            value=value,
            information_source=source,
        )
    payload = {"patient_examination_id": selector_context.patient_examination.pk}
    response = logged_in_client.post(
        f"{API_PREFIX}/segment-frame-selector",
        data=_json_body(payload),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    report = PatientExaminationReport.objects.get(patient_examination=video.examination)
    key = str(selector_context.segment.pk)
    selections = validate_segment_selection_map(
        report.editor_payload["report_segment_frame_selections"]
    )
    selection = selections[key]
    assert selection.get("frame_number") == (17 if human_positive else 12)
    assert selection.get("selection_source") == "auto_populate"

    # A later explicit choice remains authoritative on automatic replay.
    response = logged_in_client.patch(
        f"{API_PREFIX}/segment-frame-selector",
        data=_json_body(
            {
                **payload,
                "segment_id": selector_context.segment.pk,
                "action": "set",
                "frame_number": 15,
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    report.refresh_from_db()
    manual_payload = report.editor_payload
    response = logged_in_client.post(
        f"{API_PREFIX}/segment-frame-selector",
        data=_json_body(payload),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    report.refresh_from_db()
    assert report.editor_payload == manual_payload
    assert (
        PatientExaminationReport.objects.filter(
            patient_examination=video.examination
        ).count()
        == 1
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "invalid",
    [
        {"limit": 0},
        {"limit": 51},
        {"limit": True},
        {"limit": "5"},
        {"action": "replace"},
        {"unknown": 1},
    ],
)
def test_auto_selection_rejects_invalid_command_before_persistence(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    invalid: dict[str, object],
) -> None:
    response = logged_in_client.post(
        f"{API_PREFIX}/segment-frame-selector",
        data=_json_body({"patient_examination_id": patient_examination.pk, **invalid}),
        content_type="application/json",
    )
    assert response.status_code == 422, response.content
    assert not PatientExaminationReport.objects.filter(
        patient_examination=patient_examination
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("validated", [True, False])
def test_auto_selection_respects_media_validation_and_exclusive_segment_end(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    validated: bool,
) -> None:
    from endoreg_db.models import ImageClassificationAnnotation, Label

    video = cast(VideoFile, selector_context.video)
    video.state = create_media_state(
        VideoState, anonymized=True, anonymization_validated=validated
    )
    video.save(update_fields=["state"])
    source, _ = InformationSource.objects.get_or_create(name="human_annotation")
    label, _ = Label.objects.get_or_create(name="auto-report-boundary")
    # The end frame is outside the segment; unvalidated interior frames are also excluded.
    for number in [20] if validated else [12, 20]:
        ImageClassificationAnnotation.objects.create(
            frame=Frame.objects.get(video=video, frame_number=number),
            label=label,
            value=True,
            information_source=source,
        )
    response = logged_in_client.post(
        f"{API_PREFIX}/segment-frame-selector",
        data=_json_body(
            {"patient_examination_id": selector_context.patient_examination.pk}
        ),
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    report = PatientExaminationReport.objects.get(patient_examination=video.examination)
    assert report.editor_payload["report_segment_frame_selections"] == {}


GERMAN_NAME_FINDING = "post_resection_wound"


def _attach_selector_finding(
    selector_context: SimpleNamespace, finding_name: str
) -> PatientFinding:
    examination = cast(PatientExamination, selector_context.patient_examination)
    finding, _ = Finding.objects.get_or_create(name=finding_name)
    patient_finding = PatientFinding.objects.create(
        patient_examination=examination, finding=finding
    )
    cast(LabelVideoSegment, selector_context.segment).patient_findings.add(
        patient_finding
    )
    return patient_finding


@pytest.mark.django_db
def test_segment_frame_selector_exposes_german_finding_name(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    expected = (
        terminology_loader.get_terminology_service()
        .load("star_upper_gi", "0.1.2")
        .finding[GERMAN_NAME_FINDING]
        .name_de
    )
    assert expected and expected != GERMAN_NAME_FINDING
    patient_finding = _attach_selector_finding(selector_context, GERMAN_NAME_FINDING)

    response = logged_in_client.get(
        _selector_url(selector_context.patient_examination.pk)
    )

    assert response.status_code == 200, response.content
    item = _get_segment_item(
        cast(SegmentFrameSelectorResponseData, response.json()),
        segment_id=selector_context.segment.pk,
    )
    expected_attached = {
        "patient_finding_id": patient_finding.pk,
        "finding_id": patient_finding.finding_id,
        "finding_name": GERMAN_NAME_FINDING,
        "finding_name_de": expected,
    }
    assert item["attached_finding"] == expected_attached
    assert item["attached_findings"] == [expected_attached]
    # The selector label has no catalogue German name: null, not the identifier.
    assert item["label_name"] is None
    assert item["label_name_de"] is None


@pytest.mark.django_db
def test_segment_frame_selector_german_name_is_null_outside_pinned_terminology(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    _attach_selector_finding(selector_context, "selector_unknown_finding")

    response = logged_in_client.get(
        _selector_url(selector_context.patient_examination.pk)
    )

    assert response.status_code == 200, response.content
    item = _get_segment_item(
        cast(SegmentFrameSelectorResponseData, response.json()),
        segment_id=selector_context.segment.pk,
    )
    attached = item["attached_finding"]
    assert attached["finding_name"] == "selector_unknown_finding"
    assert attached["finding_name_de"] is None


@pytest.mark.django_db
def test_segment_frame_selector_german_name_is_null_without_pinned_terminology(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    PatientExamination.objects.filter(
        pk=selector_context.patient_examination.pk
    ).update(knowledge_base_module="", knowledge_base_version="")
    _attach_selector_finding(selector_context, GERMAN_NAME_FINDING)

    response = logged_in_client.get(
        _selector_url(selector_context.patient_examination.pk)
    )

    assert response.status_code == 200, response.content
    attached = _get_segment_item(
        cast(SegmentFrameSelectorResponseData, response.json()),
        segment_id=selector_context.segment.pk,
    )["attached_finding"]
    assert attached["finding_name"] == GERMAN_NAME_FINDING
    assert attached["finding_name_de"] is None


@pytest.mark.django_db
def test_segment_frame_selector_fails_closed_for_unloadable_pinned_terminology(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
    packaged_registry: Path,
) -> None:
    del packaged_registry
    PatientExamination.objects.filter(
        pk=selector_context.patient_examination.pk
    ).update(knowledge_base_module="unknown_module", knowledge_base_version="9.9.9")
    _attach_selector_finding(selector_context, GERMAN_NAME_FINDING)

    response = logged_in_client.get(
        _selector_url(selector_context.patient_examination.pk)
    )

    assert response.status_code == 409, response.content
    assert "deutsche Befundnamen" in response.json()["detail"]


def test_report_frame_caption_prefers_german_names() -> None:
    from endoreg_db.views.patient_report.patient_examination_report import (
        PatientExaminationReportApi,
    )

    segment = cast(
        LabelVideoSegment,
        SimpleNamespace(label=SimpleNamespace(name="polyp", name_de="Polyp")),
    )
    unnamed_segment = cast(
        LabelVideoSegment,
        SimpleNamespace(label=SimpleNamespace(name="polyp", name_de=None)),
    )
    unlabelled_segment = cast(LabelVideoSegment, SimpleNamespace(label=None))
    frame = cast(Frame, SimpleNamespace(frame_number=12, timestamp=0.48))
    patient_finding = cast(
        PatientFinding, SimpleNamespace(finding=SimpleNamespace(name="polyp_finding"))
    )

    caption = PatientExaminationReportApi._frame_caption(  # pyright: ignore[reportPrivateUsage]
        segment=segment,
        frame=frame,
        patient_finding=patient_finding,
        finding_name_de="Polyp (deutsch)",
    )
    identifier_caption = PatientExaminationReportApi._frame_caption(  # pyright: ignore[reportPrivateUsage]
        segment=unnamed_segment,
        frame=frame,
        patient_finding=patient_finding,
    )
    unlabelled_caption = PatientExaminationReportApi._frame_caption(  # pyright: ignore[reportPrivateUsage]
        segment=unlabelled_segment,
        frame=frame,
        patient_finding=None,
    )

    assert caption == "Polyp | Bild 12 | 0.5s | Polyp (deutsch)"
    assert identifier_caption == "polyp | Bild 12 | 0.5s | polyp_finding"
    assert unlabelled_caption == "KI-Vorhersage | Bild 12 | 0.5s"


@pytest.mark.django_db
def test_segment_frame_selector_exposes_german_label_name(
    logged_in_client: Client,
    selector_context: SimpleNamespace,
) -> None:
    from endoreg_db.models import Label

    named = Label.objects.create(name="selector_polyp_label", name_de="Polyp")
    segment = cast(LabelVideoSegment, selector_context.segment)
    segment.label = named
    segment.save(update_fields=["label"])
    unnamed_segment = LabelVideoSegment.objects.create(
        video_file=selector_context.video,
        label=Label.objects.create(name="selector_unnamed_label"),
        start_frame_number=30,
        end_frame_number=40,
    )
    _set_segment_reviewed(unnamed_segment)

    response = logged_in_client.get(
        _selector_url(selector_context.patient_examination.pk)
    )

    assert response.status_code == 200, response.content
    data = cast(SegmentFrameSelectorResponseData, response.json())
    item = _get_segment_item(data, segment_id=segment.pk)
    assert item["label_name"] == "selector_polyp_label"
    assert item["label_name_de"] == "Polyp"
    unnamed = _get_segment_item(data, segment_id=unnamed_segment.pk)
    assert unnamed["label_name"] == "selector_unnamed_label"
    assert unnamed["label_name_de"] is None


@pytest.mark.django_db
def test_standalone_intervention_snapshot_and_clear(
    logged_in_client: Client,
    patient_examination: PatientExamination,
    packaged_registry: Path,
) -> None:
    examination = patient_examination.examination_safe
    examination.name = "colonoscopy"
    examination.save(update_fields=["name"])
    patient_examination.knowledge_base_module = "dgvs_reporting"
    patient_examination.knowledge_base_version = "0.1.0"
    patient_examination.save(
        update_fields=["knowledge_base_module", "knowledge_base_version"]
    )
    submission = {
        "patient_examination_id": patient_examination.pk,
        "template_name": "colonoscopy",
        "knowledge_base_module": "dgvs_reporting",
        "knowledge_base_version": "0.1.0",
    }

    def submit(**changes: object):
        return logged_in_client.post(
            f"{API_PREFIX}/save-submission",
            data={**submission, **changes},
            content_type="application/json",
        )

    selected = ["endoscopy_biopsy_grasper_generic"]
    assert submit(patient_interventions=["unknown"]).status_code == 422
    assert submit(patient_interventions=selected * 2).status_code == 422
    first = submit(patient_interventions=selected)
    assert first.status_code == 201, first.content
    snapshot = first.json()["persisted_dtypes_record"]
    assert snapshot["patient_findings"] == []
    assert snapshot["patient_interventions"] == selected
    detail = logged_in_client.get(
        f"/api/patient-examinations/{patient_examination.pk}/"
    )
    assert detail.status_code == 200, detail.content
    assert detail.json()["patient_interventions"] == selected
    assert (
        submit().json()["persisted_dtypes_record"]["patient_interventions"] == selected
    )
    cleared = submit(patient_interventions=[])
    assert cleared.status_code == 201
    assert not cleared.json()["persisted_dtypes_record"].get("patient_interventions")
    report = PatientExaminationReport.objects.get(pk=first.json()["report"]["id"])
    assert report.dtypes_record == snapshot
