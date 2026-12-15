from __future__ import annotations

from endoreg_db.utils.storage.files import canonical_media_name
from endoreg_db.utils.storage.report_fields import (
    ReportArtifactFieldFile,
    report_staging_path,
)
from endoreg_db.utils.hashs import get_file_hash

import json
from dataclasses import dataclass
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Protocol, cast

from django.contrib.auth import get_user_model
from django.contrib.auth.models import User as AuthUser
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from lx_dtypes.models.contracts.knowledge_base import KnowledgeBaseIdentity
from lx_dtypes.models.contracts.json_types import JsonValue
from lx_dtypes.models.contracts.pdf_file import PdfFileMetaJsonObject
from lx_dtypes.models.contracts.patient_examination_report import (
    report_json_safe,
    validate_segment_selection_map,
)
from lx_dtypes.terminology.terminology_loader import load_module_kb
from lx_dtypes.terminology.terminology_service import TerminologyError

from endoreg_db.models.administration.person.user.portal_user_information import (
    PortalUserInfo,
)
from endoreg_db.models.administration.person.patient.patient_hash_alias import (
    PatientHashAlias,
)
from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.pdf.report_file import AnonymExaminationReport
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.medical.patient.patient_examination_indication import (
    PatientExaminationIndication,
)
from endoreg_db.models.medical.examination.examination_indication import (
    ExaminationIndication,
    ExaminationIndicationClassificationChoice,
)
from endoreg_db.models.other.gender import Gender
from endoreg_db.models.report.patient_examination_report import PatientExaminationReport
from endoreg_db.schemas import validate_raw_pdf_meta_payload
from endoreg_db.schemas.report_persistence import (
    report_language_from_editor_payload,
    validate_report_editor_payload,
)
from endoreg_db.services.raw_pdf_files.integrity import (
    ProcessedReportIntegrityError,
    require_usable_completed_report,
)
from endoreg_db.services.runtime.status_writers import (
    set_patient_examination_report_status,
)
from endoreg_db.services.reports.structured_records import (
    persist_patient_examination_dtypes_record_from_ledger,
)
from endoreg_db.services.reports.frame_selection import SEGMENT_FRAME_SELECTIONS_KEY
from endoreg_db.services.reports.finding_sync import sync_report_findings
from endoreg_db.services.reports.history import get_patient_examination_history_context
from endoreg_db.services.reports.patient_context import update_report_patient_context
from endoreg_db.services.reports.runtime_validation import (
    validate_final_report_submission,
)
from lx_dtypes.models.contracts.patient_examination_report import (
    report_json_safe_dict,
)

User = get_user_model()


class ReportPersistenceValidationError(ValueError):
    """A report submission violated a client-facing persistence invariant."""

    def __init__(self, detail: Mapping[str, str]) -> None:
        self.detail = dict(detail)
        super().__init__(json.dumps(self.detail, sort_keys=True))


class ReportKnowledgeBaseRegistryUnavailableError(RuntimeError):
    """Deployment-owned knowledge-base resolution is unavailable."""


class _PatientContextLike(Protocol):
    dob: date | None
    first_name: str
    last_name: str
    gender_id: int | None
    gender: Gender | None
    center_id: int | None
    center: Center | None

    def save(self, *args: object, **kwargs: object) -> None: ...


class _PatientExaminationReportLike(Protocol):
    id: int
    template_name: str
    template_version: str
    template_hash: str
    knowledge_base_module: str
    knowledge_base_version: str
    language: str
    title: str
    status: str
    editor_payload: Mapping[str, object]
    patient_context_snapshot: Mapping[str, object]
    history_context_snapshot: Mapping[str, object]
    runtime_validation_snapshot: Mapping[str, object]
    rendered_text: str
    version: int
    patient_examination: PatientExamination
    created_by: AuthUser | None
    updated_by: AuthUser | None
    finalized_at: datetime | None
    finalized_by: AuthUser | None

    def save(self, *args: object, **kwargs: object) -> None: ...


@dataclass(slots=True)
class SaveReportSubmissionResult:
    report: PatientExaminationReport
    created: bool
    warnings: list[str]
    history_context: dict[str, object]
    persisted_dtypes_record: dict[str, object] | None = None
    persisted_dtypes_record_updated_at: datetime | None = None
    persisted_report_artifact_id: int | None = None
    persisted_pdf_artifact_id: int | None = None


@dataclass(frozen=True, slots=True)
class _FindingsSyncResult:
    warnings: list[str]
    persisted_record: dict[str, object] | None
    persisted_record_updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class _ResolvedIndicationSelection:
    indication: ExaminationIndication
    choice: ExaminationIndicationClassificationChoice | None


def _normalize_pdf_meta_payload(
    value: dict[str, object],
) -> PdfFileMetaJsonObject:
    validated_pdf_meta = validate_raw_pdf_meta_payload(value)
    return cast(PdfFileMetaJsonObject, validated_pdf_meta or {})


def persist_report_pdf_artifact(
    report: PatientExaminationReport,
    patient_examination: PatientExamination,
    *,
    rendered_text: str = "",
    section_blocks: Sequence[Mapping[str, object]] | None = None,
    frame_image_paths: list[str] | None = None,
    frame_captions: list[str] | None = None,
    patient_identity: Mapping[str, object] | None = None,
    strict_renderer: bool = True,
) -> tuple[int | None, int | None]:
    """
    Create linked complete report artifacts; renderer failures propagate.

    The legacy ``strict_renderer`` keyword remains accepted only as true.

    Returns:
        (anonym_examination_report_id, raw_pdf_file_id)
    """
    if not strict_renderer:
        raise ReportPersistenceValidationError(
            {"strict_renderer": "Lossy report rendering is not supported."}
        )
    report_ref = cast(_PatientExaminationReportLike, report)
    patient_obj = patient_examination.patient
    assert patient_obj is not None, (
        "PatientExamination must have an associated patient."
    )
    patient = patient_obj
    patient_ref = cast(_PatientContextLike, patient)
    center = patient_ref.center
    report_date = patient_examination.date_start

    report_id = report_ref.id
    pdf_body = rendered_text or report_ref.rendered_text or ""
    pdf_meta_input: dict[str, object] = {
        "source": "patient_examination_report",
        "patient_examination_report_id": report_id,
        "template_name": report_ref.template_name,
        "template_version": report_ref.template_version,
        "template_hash": report_ref.template_hash,
        "version": report_ref.version,
        "status": report_ref.status,
        "generated_at": timezone.now().isoformat(),
    }
    if report_ref.editor_payload:
        pdf_meta_input["editor_payload"] = report_ref.editor_payload
    pdf_meta = _normalize_pdf_meta_payload(pdf_meta_input)
    renderer_section_blocks = (
        None if section_blocks is None else [dict(block) for block in section_blocks]
    )
    renderer_patient_identity = (
        None if patient_identity is None else dict(patient_identity)
    )

    with report_staging_path() as out_path:
        from endoreg_db.services.reports.pdf_renderer import (
            build_report_template_pdf_payload,
            render_pdf_with_rust_renderer,
        )

        payload = build_report_template_pdf_payload(
            report=report,
            patient_examination=patient_examination,
            section_blocks=renderer_section_blocks,
            frame_image_paths=frame_image_paths,
            frame_captions=frame_captions,
            patient_identity=renderer_patient_identity,
        )
        render_pdf_with_rust_renderer(payload, output_path=out_path)
        pdf_hash = get_file_hash(out_path)
        pdf_bytes = out_path.read_bytes()

    full_report = AnonymExaminationReport.objects.filter(
        meta__patient_examination_report_id=report_id
    ).first()
    if full_report is None:
        full_report = AnonymExaminationReport(
            patient_examination=patient_examination,
            patient=patient,
            center=center,
        )
    full_report.patient = patient
    full_report.center = center
    full_report.text = pdf_body
    full_report.meta = pdf_meta
    full_report.date = report_date
    full_report.time = None

    pdf_filename = canonical_media_name(pdf_hash, ".pdf")

    # Keep full report file in sync too (optional but useful for timeline/display)
    full_report.file.save(pdf_filename, ContentFile(pdf_bytes), save=False)
    full_report.save()

    raw_pdf = RawPdfFile.objects.filter(anonym_examination_report=full_report).first()
    raw_pdf_is_new = raw_pdf is None
    if raw_pdf is None:
        raw_pdf = RawPdfFile(
            pdf_hash=pdf_hash,
            patient=patient,
            examination=patient_examination,
            center=center,
            text=pdf_body,
            raw_meta=pdf_meta,
            anonym_examination_report=full_report,
        )
    else:
        raw_pdf.patient = patient
        raw_pdf.examination = patient_examination
        raw_pdf.center = center
        raw_pdf.text = pdf_body
        raw_pdf.raw_meta = pdf_meta
        raw_pdf.anonym_examination_report = full_report
        if raw_pdf.pdf_hash != pdf_hash:
            # Avoid unique collision if a different row already owns the same content hash.
            collision = (
                RawPdfFile.objects.exclude(pk=raw_pdf.pk)
                .filter(pdf_hash=pdf_hash)
                .exists()
            )
            if collision:
                pdf_hash = ReportArtifactFieldFile.hash_content(
                    ContentFile(
                        pdf_bytes
                        + f"|report:{report_id}|v:{report_ref.version}".encode("utf-8")
                    )
                )
            raw_pdf.pdf_hash = pdf_hash

    # New object may also collide with an existing row hash.
    if raw_pdf_is_new and RawPdfFile.objects.filter(pdf_hash=raw_pdf.pdf_hash).exists():
        raw_pdf.pdf_hash = ReportArtifactFieldFile.hash_content(
            ContentFile(
                pdf_bytes
                + f"|report:{report_id}|v:{report_ref.version}".encode("utf-8")
            )
        )

    raw_pdf.file.save(
        canonical_media_name(raw_pdf.pdf_hash, ".pdf"),
        ContentFile(pdf_bytes),
        save=False,
    )
    raw_pdf.save()

    return full_report.pk, raw_pdf.pk


def sync_report_indications(
    patient_examination: PatientExamination,
    indications_payload: Sequence[Mapping[str, object]] | None,
    *,
    replace: bool = True,
) -> None:
    if indications_payload is None:
        return

    resolved = [
        _resolve_indication_selection(patient_examination, item)
        for item in indications_payload
    ]
    if replace:
        patient_examination.indications.all().delete()
    for selection in resolved:
        existing = PatientExaminationIndication.objects.filter(
            patient_examination=patient_examination,
            examination_indication=selection.indication,
            indication_choice=selection.choice,
        )
        if replace or not existing.exists():
            PatientExaminationIndication.objects.create(
                patient_examination=patient_examination,
                examination_indication=selection.indication,
                indication_choice=selection.choice,
            )


def _positive_integer(value: object, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ReportPersistenceValidationError(
            {field_name: "A positive integer is required."}
        )
    return value


def _resolve_indication_selection(
    patient_examination: PatientExamination,
    item: Mapping[str, object],
) -> _ResolvedIndicationSelection:
    indication_id = _positive_integer(
        item.get("examination_indication_id", item.get("examination_indication")),
        field_name="examination_indication_id",
    )
    indication = ExaminationIndication.objects.filter(pk=indication_id).first()
    if indication is None:
        raise ReportPersistenceValidationError(
            {"examination_indication_id": "Unknown examination indication."}
        )
    examination_id = patient_examination.examination_id
    if (
        examination_id is not None
        and not indication.examinations.filter(pk=examination_id).exists()
    ):
        raise ReportPersistenceValidationError(
            {
                "examination_indication_id": (
                    "Examination indication is not allowed for this examination."
                )
            }
        )

    choice_value = item.get("indication_choice_id", item.get("indication_choice"))
    if choice_value in (None, ""):
        return _ResolvedIndicationSelection(indication=indication, choice=None)
    choice_id = _positive_integer(choice_value, field_name="indication_choice_id")
    choice = ExaminationIndicationClassificationChoice.objects.filter(
        pk=choice_id
    ).first()
    if choice is None:
        raise ReportPersistenceValidationError(
            {"indication_choice_id": "Unknown indication choice."}
        )
    if not indication.classifications.filter(choices=choice).exists():
        raise ReportPersistenceValidationError(
            {
                "indication_choice_id": (
                    "Indication choice is not allowed for this examination indication."
                )
            }
        )
    return _ResolvedIndicationSelection(indication=indication, choice=choice)


def report_media_identity(examination: PatientExamination) -> Q:
    """Resolve media against the same center, patient and examination identity."""
    patient = examination.patient
    if patient.center_id is None or not patient.patient_hash or not examination.hash:
        return Q(pk__in=[])
    aliases = PatientHashAlias.objects.filter(
        patient=patient, center_id=patient.center_id
    )
    return Q(
        Q(sensitive_meta__patient_hash=patient.patient_hash)
        | Q(sensitive_meta__patient_hash__in=aliases.values("patient_hash")),
        Q(sensitive_meta__pseudo_patient__isnull=True)
        | Q(sensitive_meta__pseudo_patient=patient),
        Q(sensitive_meta__pseudo_examination__isnull=True)
        | Q(sensitive_meta__pseudo_examination=examination),
        examination=examination,
        patient=patient,
        center_id=patient.center_id,
        sensitive_meta__center_id=patient.center_id,
        sensitive_meta__examination_hash=examination.hash,
    )


def authored_final_reports() -> QuerySet[PatientExaminationReport]:
    """Completed structured annotations with an attributable saved author."""
    return PatientExaminationReport.objects.filter(
        status=PatientExaminationReport.Status.FINAL,
        is_active=True,
        dtypes_record__isnull=False,
        updated_by__isnull=False,
    )


def eligible_report_documents(examination: PatientExamination) -> QuerySet[RawPdfFile]:
    return (
        RawPdfFile.objects.filter(
            report_media_identity(examination),
            state__anonymization_validated=True,
            state__anonymized=True,
            state__sensitive_meta_processed=True,
            state__processing_error=False,
            state__processed_file_sha256__regex=r"^[0-9a-f]{64}$",
            processed_file__gt="",
        )
        .exclude(
            Q(raw_meta__has_key="integrity_status")
            & Q(raw_meta__integrity_status__iexact="lost")
        )
        .exclude(
            Q(raw_meta__has_key="source")
            & Q(raw_meta__source="patient_examination_report")
        )
        .order_by("pk")
    )


def validated_report_source_documents(
    examination: PatientExamination, ids: Sequence[int]
) -> list[RawPdfFile]:
    documents = list(
        eligible_report_documents(examination)
        .filter(pk__in=ids)
        .select_related("state", "sensitive_meta")
        .select_for_update(of=("self", "state", "sensitive_meta"))
    )
    if len(documents) != len(ids):
        raise ReportPersistenceValidationError(
            {
                "source_document_ids": "Select unique validated source documents belonging to this examination."
            }
        )
    try:
        for document in documents:
            require_usable_completed_report(document)
    except ProcessedReportIntegrityError as exc:
        raise ReportPersistenceValidationError(
            {"source_document_ids": "The approved source PDF could not be verified."}
        ) from exc
    return documents


def _resolve_submission_examination(
    patient_examination_id: int,
) -> PatientExamination:
    patient_examination = (
        PatientExamination.objects.select_for_update(of=("self",))
        .select_related("patient", "examination")
        .filter(pk=patient_examination_id)
        .first()
    )
    if patient_examination is None:
        raise ReportPersistenceValidationError(
            {"patient_examination_id": "PatientExamination not found."}
        )
    return patient_examination


def _bind_submission_knowledge_base_identity(
    patient_examination: PatientExamination,
    *,
    module_name: str,
    version: str,
) -> None:
    if not module_name and not version:
        return
    if not module_name or not version:
        raise ReportPersistenceValidationError(
            {
                "knowledge_base_module": (
                    "knowledge_base_module and knowledge_base_version must be "
                    "submitted together."
                )
            }
        )
    try:
        identity = KnowledgeBaseIdentity(
            knowledge_base_module=module_name,
            knowledge_base_version=version,
        )
        load_module_kb(
            identity.knowledge_base_module,
            version=identity.knowledge_base_version,
        )
    except TerminologyError as exc:
        # A missing registry is a deployment failure even when the terminology
        # service reports 404. Unknown module identities have no I/O cause.
        if exc.status >= 500 or isinstance(exc.__cause__, OSError):
            raise ReportKnowledgeBaseRegistryUnavailableError(str(exc)) from exc
        raise ReportPersistenceValidationError(
            {"knowledge_base_module": str(exc)}
        ) from exc
    except (LookupError, ValueError) as exc:
        raise ReportPersistenceValidationError(
            {"knowledge_base_module": str(exc)}
        ) from exc
    expected = (
        identity.knowledge_base_module,
        identity.knowledge_base_version,
    )
    if (
        patient_examination.knowledge_base_module,
        patient_examination.knowledge_base_version,
    ) == expected:
        return
    patient_examination.knowledge_base_module = identity.knowledge_base_module
    patient_examination.knowledge_base_version = identity.knowledge_base_version
    patient_examination.save(
        update_fields=["knowledge_base_module", "knowledge_base_version"]
    )


def _resolve_submission_report(
    patient_examination: PatientExamination,
    *,
    report_id: int | None,
) -> tuple[PatientExaminationReport, bool]:
    if report_id is None:
        return (
            PatientExaminationReport(patient_examination=patient_examination),
            True,
        )
    report = (
        PatientExaminationReport.objects.select_for_update()
        .filter(pk=report_id, patient_examination=patient_examination)
        .first()
    )
    if report is None:
        raise ReportPersistenceValidationError(
            {"report_id": "Report not found for patient examination."}
        )
    return report, False


def _validate_submission_version(
    report: _PatientExaminationReportLike,
    *,
    created: bool,
    expected_version: int | None,
) -> None:
    if expected_version is None or created or report.version == expected_version:
        return
    raise ReportPersistenceValidationError(
        {
            "expected_version": (
                f"Version conflict. Current version is {report.version}, "
                f"expected {expected_version}."
            )
        }
    )


def _sync_submission_clinical_context(
    patient_examination: PatientExamination,
    *,
    patient_data: Mapping[str, object] | None,
    patient_interventions: list[str] | None,
    indications: Sequence[Mapping[str, object]] | None,
    findings: Sequence[Mapping[str, object]] | None,
    user: AuthUser | None,
) -> _FindingsSyncResult:
    if patient_interventions is not None:
        from lx_dtypes.django.api.findings_routes import examination_interventions

        if (
            not patient_examination.examination_id
            or not patient_examination.knowledge_base_module
            or not patient_examination.knowledge_base_version
        ):
            raise ReportPersistenceValidationError(
                {"patient_interventions": "A pinned examination is required."}
            )
        allowed = examination_interventions(
            patient_examination.examination_safe.name,
            patient_examination.knowledge_base_module,
            patient_examination.knowledge_base_version,
        )
        if set(patient_interventions).difference(allowed):
            raise ReportPersistenceValidationError(
                {
                    "patient_interventions": "Intervention not allowed for this examination."
                }
            )
    if patient_data:
        update_report_patient_context(patient_examination, patient_data)
    if indications is not None:
        sync_report_indications(patient_examination, indications)
    warnings: list[str] = []
    if findings is None:
        warnings.append(
            "No findings payload provided; normalized findings were not synced."
        )
        if (
            patient_examination.examination_id is None
            or not patient_examination.knowledge_base_module
            or not patient_examination.knowledge_base_version
        ):
            return _FindingsSyncResult(
                warnings=warnings,
                persisted_record=None,
                persisted_record_updated_at=None,
            )
    else:
        sync_report_findings(patient_examination, findings, user=user)
    persisted_record = cast(
        dict[str, object],
        persist_patient_examination_dtypes_record_from_ledger(
            patient_examination, patient_interventions=patient_interventions
        ),
    )
    return _FindingsSyncResult(
        warnings=warnings,
        persisted_record=persisted_record,
        persisted_record_updated_at=patient_examination.dtypes_record_updated_at,
    )


def _apply_submission_report_fields(
    report: _PatientExaminationReportLike,
    *,
    created: bool,
    user: AuthUser | None,
    template_name: str,
    template_version: str,
    template_hash: str,
    title: str,
    editor_payload: Mapping[str, object] | None,
    rendered_text: str,
    patient_data: Mapping[str, object] | None,
    history_context: Mapping[str, object],
    patient_examination: PatientExamination,
    runtime_validation: Mapping[str, object],
) -> None:
    report.template_name = template_name
    report.template_version = _value_or_default(template_version, "")
    report.template_hash = _value_or_default(template_hash, "")
    report.title = _value_or_default(title, report.title)
    canonical_editor_payload = validate_report_editor_payload(
        _mapping_or_empty(editor_payload),
        default_language="de",
    )
    canonical_editor_payload.pop(SEGMENT_FRAME_SELECTIONS_KEY, None)
    if SEGMENT_FRAME_SELECTIONS_KEY in report.editor_payload:
        canonical_editor_payload[SEGMENT_FRAME_SELECTIONS_KEY] = report_json_safe(
            validate_segment_selection_map(
                report.editor_payload[SEGMENT_FRAME_SELECTIONS_KEY]
            )
        )
    report.editor_payload = canonical_editor_payload
    report.language = report_language_from_editor_payload(canonical_editor_payload)
    report.knowledge_base_module = patient_examination.knowledge_base_module
    report.knowledge_base_version = patient_examination.knowledge_base_version
    report.rendered_text = _value_or_default(rendered_text, "")
    report.patient_context_snapshot = report_json_safe_dict(
        cast(Mapping[str, JsonValue], _mapping_or_empty(patient_data))
    )
    report.history_context_snapshot = report_json_safe_dict(
        cast(Mapping[str, JsonValue], history_context)
    )
    report.runtime_validation_snapshot = report_json_safe_dict(
        cast(Mapping[str, JsonValue], runtime_validation)
    )
    report.updated_by = user
    if created:
        report.created_by = user
        report.version = 1
    else:
        report.version += 1


def _value_or_default(value: str, default: str) -> str:
    return value if value else default


def _mapping_or_empty(
    value: Mapping[str, object] | None,
) -> Mapping[str, object]:
    return value if value is not None else {}


def _apply_submission_finalization(
    report: _PatientExaminationReportLike,
    *,
    user: AuthUser | None,
) -> None:
    if report.status == PatientExaminationReport.Status.FINAL.value:
        report.finalized_at = timezone.now()
        report.finalized_by = user
        return
    report.finalized_at = None
    report.finalized_by = None


def _clear_finalized_submission_draft(
    patient_examination: PatientExamination,
    *,
    report_status: str,
    report_id: int,
) -> None:
    if report_status != PatientExaminationReport.Status.FINAL.value:
        return
    active_report_id = patient_examination.report_draft.get("active_report_id")
    if active_report_id is not None and active_report_id != report_id:
        return
    patient_examination.report_draft = {}
    patient_examination.draft_updated_at = None
    patient_examination.save(update_fields=["report_draft", "draft_updated_at"])


def _persist_final_report_artifacts(
    report: PatientExaminationReport,
    patient_examination: PatientExamination,
    *,
    report_status: str,
    rendered_text: str,
) -> tuple[int | None, int | None]:
    if report_status != PatientExaminationReport.Status.FINAL.value:
        return None, None
    return persist_report_pdf_artifact(
        report,
        patient_examination,
        rendered_text=rendered_text,
        strict_renderer=True,
    )


@transaction.atomic
def save_report_submission(
    *,
    patient_examination_id: int,
    template_name: str,
    knowledge_base_module: str = "",
    knowledge_base_version: str = "",
    editor_payload: Mapping[str, object] | None = None,
    rendered_text: str = "",
    status: str = PatientExaminationReport.Status.DRAFT.value,
    user: object | None = None,
    report_id: int | None = None,
    expected_version: int | None = None,
    patient_data: Mapping[str, object] | None = None,
    patient_interventions: list[str] | None = None,
    indications: Sequence[Mapping[str, object]] | None = None,
    findings: Sequence[Mapping[str, object]] | None = None,
    source_document_ids: Sequence[int] | None = None,
    title: str = "",
    template_version: str = "",
    template_hash: str = "",
    history_limit: int = 5,
) -> SaveReportSubmissionResult:
    """
    Persist an edited report and its clinical snapshot in one transaction.

    Persists:
    - report artifact (`PatientExaminationReport`)
    - patient demographics (allowlisted subset)
    - examination indications
    - normalized patient findings/classifications/interventions
    """
    if not template_name:
        raise ReportPersistenceValidationError(
            {"template_name": "template_name is required."}
        )
    user_ref = cast(AuthUser | None, user)
    patient_examination = _resolve_submission_examination(patient_examination_id)
    _bind_submission_knowledge_base_identity(
        patient_examination,
        module_name=knowledge_base_module,
        version=knowledge_base_version,
    )
    report, created = _resolve_submission_report(
        patient_examination,
        report_id=report_id,
    )
    report_ref = cast(_PatientExaminationReportLike, report)
    if report_ref.updated_by is not None and report_ref.updated_by != user_ref:
        raise ReportPersistenceValidationError(
            {"report_id": "Create a separate report for this annotator."}
        )
    selected_ids = source_document_ids
    if selected_ids is None and not created:
        selected_ids = list(report.source_documents.values_list("pk", flat=True))
    documents = (
        validated_report_source_documents(patient_examination, selected_ids)
        if selected_ids
        else []
    )
    _validate_submission_version(
        report_ref,
        created=created,
        expected_version=expected_version,
    )
    findings_result = _sync_submission_clinical_context(
        patient_examination,
        patient_data=patient_data,
        patient_interventions=patient_interventions,
        indications=indications,
        findings=findings,
        user=user_ref,
    )
    warnings = findings_result.warnings

    history_context = get_patient_examination_history_context(
        patient_examination, limit=history_limit
    )
    runtime_validation = (
        validate_final_report_submission(
            patient_examination,
            template_name=template_name,
        )
        if status == PatientExaminationReport.Status.FINAL.value
        else {}
    )
    set_patient_examination_report_status(
        report,
        _value_or_default(status, PatientExaminationReport.Status.DRAFT.value),
    )
    _apply_submission_report_fields(
        report_ref,
        created=created,
        user=user_ref,
        template_name=template_name,
        template_version=template_version,
        template_hash=template_hash,
        title=title,
        editor_payload=editor_payload,
        rendered_text=rendered_text,
        patient_data=patient_data,
        history_context=history_context,
        patient_examination=patient_examination,
        runtime_validation=runtime_validation,
    )
    _apply_submission_finalization(report_ref, user=user_ref)
    report.dtypes_record = patient_examination.dtypes_record
    report.dtypes_record_updated_at = patient_examination.dtypes_record_updated_at
    profile = (
        PortalUserInfo.objects.filter(user=user_ref).first()
        if user_ref is not None
        else None
    )
    report.author_profession = profile.annotation_profession or "" if profile else ""
    report.author_academic_titles = (
        profile.annotation_academic_titles if profile else []
    )
    from endoreg_db.services.clinical_lifecycle.persistence import (
        journal_report_annotation_changes,
    )

    source_ids = {int(doc.pk) for doc in documents}
    if not created:
        source_ids.update(report.source_documents.values_list("pk", flat=True))
    with journal_report_annotation_changes(source_ids, user_ref):
        report_ref.save()
        if source_document_ids is not None:
            report.source_documents.set(documents)
    _clear_finalized_submission_draft(
        patient_examination,
        report_status=report_ref.status,
        report_id=report_ref.id,
    )
    persisted_report_artifact_id, persisted_pdf_artifact_id = (
        _persist_final_report_artifacts(
            report,
            patient_examination,
            report_status=report_ref.status,
            rendered_text=report_ref.rendered_text,
        )
    )

    return SaveReportSubmissionResult(
        report=report,
        created=created,
        warnings=warnings,
        history_context=cast(dict[str, object], history_context),
        persisted_dtypes_record=findings_result.persisted_record,
        persisted_dtypes_record_updated_at=(
            findings_result.persisted_record_updated_at
        ),
        persisted_report_artifact_id=persisted_report_artifact_id,
        persisted_pdf_artifact_id=persisted_pdf_artifact_id,
    )


@transaction.atomic
def delete_report_draft(
    *,
    patient_examination_id: int,
    report_id: int,
    expected_version: int,
    user: AuthUser | None = None,
) -> None:
    """Delete only a draft, serialized with report saves on the examination lock."""
    examination = _resolve_submission_examination(patient_examination_id)
    report, _ = _resolve_submission_report(examination, report_id=report_id)
    if report.updated_by_id is not None and report.updated_by != user:
        raise ReportPersistenceValidationError(
            {"report_id": "Only the annotator can delete this draft."}
        )
    if report.status != PatientExaminationReport.Status.DRAFT:
        raise ReportPersistenceValidationError(
            {"status": "Finalized reports cannot be deleted."}
        )
    _validate_submission_version(
        cast(_PatientExaminationReportLike, report),
        created=False,
        expected_version=expected_version,
    )
    if examination.report_draft.get("active_report_id") == report_id:
        # Keep the revision monotonic so a stale autosave cannot resurrect the draft.
        revision = examination.report_draft.get("revision", 0)
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise ReportPersistenceValidationError(
                {"revision": "Invalid draft revision."}
            )
        examination.report_draft = {"revision": revision + 1}
        examination.draft_updated_at = timezone.now()
        examination.save(update_fields=["report_draft", "draft_updated_at"])
    report.delete()
