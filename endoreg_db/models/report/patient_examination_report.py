from __future__ import annotations

from uuid import UUID, uuid4
from typing import TYPE_CHECKING, Any, Unpack

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from lx_dtypes.models.contracts.application_settings import (
    AnnotationProfession,
    validated_annotation_academic_titles,
)
from lx_dtypes.models.contracts.patient_examination_report import ReportJsonObject

from endoreg_db.helpers.typing import DjangoModelSaveKwargs
from endoreg_db.schemas.persisted_json import validate_dtypes_p_examination_payload
from endoreg_db.schemas.report_persistence import (
    validate_persisted_report_json_object,
    validate_report_editor_payload,
    validate_report_runtime_snapshot,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile


class PatientExaminationReport(models.Model):
    if TYPE_CHECKING:
        updated_by_id: int | None

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        FINAL = "final", "Final"

    class Language(models.TextChoices):
        GERMAN = "de", "Deutsch"
        ENGLISH = "en", "English"

    uuid: models.UUIDField[UUID, UUID] = models.UUIDField(
        default=uuid4, unique=True, editable=False
    )
    source_documents: models.ManyToManyField[RawPdfFile, Any] = models.ManyToManyField(
        "RawPdfFile", related_name="annotated_reports", blank=True
    )
    author_academic_titles: models.JSONField[list[str], list[str]] = models.JSONField(
        default=list, blank=True
    )
    author_profession: models.CharField[str, str] = models.CharField(
        max_length=32, blank=True, default=""
    )

    patient_examination: models.ForeignKey[Any] = models.ForeignKey(
        "PatientExamination",
        on_delete=models.CASCADE,
        related_name="reports",
    )

    template_name: models.CharField[Any, Any] = models.CharField(max_length=255)
    template_version: models.CharField[Any, Any] = models.CharField(
        max_length=64, blank=True, default=""
    )
    template_hash: models.CharField[Any, Any] = models.CharField(
        max_length=128, blank=True, default=""
    )
    knowledge_base_module: models.CharField[Any, Any] = models.CharField(
        max_length=255, blank=True, default=""
    )
    knowledge_base_version: models.CharField[Any, Any] = models.CharField(
        max_length=255, blank=True, default=""
    )
    language: models.CharField[Any, Any] = models.CharField(
        max_length=2,
        choices=Language.choices,
        default=Language.GERMAN,
    )
    title: models.CharField[Any, Any] = models.CharField(
        max_length=255, blank=True, default=""
    )

    status: models.CharField[Any, Any] = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
    )

    # Structured editor state and persisted snapshots for reproducibility/audit.
    editor_payload: models.JSONField[ReportJsonObject, Any] = models.JSONField(
        default=dict, blank=True
    )
    patient_context_snapshot: models.JSONField[ReportJsonObject, Any] = (
        models.JSONField(default=dict, blank=True)
    )
    history_context_snapshot: models.JSONField[ReportJsonObject, Any] = (
        models.JSONField(default=dict, blank=True)
    )
    runtime_validation_snapshot: models.JSONField[ReportJsonObject, Any] = (
        models.JSONField(default=dict, blank=True)
    )
    rendered_text: models.TextField[Any, Any] = models.TextField(blank=True, default="")
    # Null means no historical snapshot exists; never substitute the live examination.
    dtypes_record: models.JSONField[ReportJsonObject | None, Any] = models.JSONField(
        null=True, blank=True, default=None
    )
    dtypes_record_updated_at: models.DateTimeField[Any, Any] = models.DateTimeField(
        null=True, blank=True
    )

    version: models.PositiveIntegerField[Any, Any] = models.PositiveIntegerField(
        default=1
    )
    is_active: models.BooleanField[Any, Any] = models.BooleanField(default=True)

    created_at: models.DateTimeField[Any, Any] = models.DateTimeField(auto_now_add=True)
    updated_at: models.DateTimeField[Any, Any] = models.DateTimeField(auto_now=True)
    finalized_at: models.DateTimeField[Any, Any] = models.DateTimeField(
        null=True, blank=True
    )

    created_by: models.ForeignKey[Any] = models.ForeignKey(
        "auth.User",
        on_delete=models.PROTECT,
        related_name="created_patient_examination_reports",
        null=True,
        blank=True,
    )
    updated_by: models.ForeignKey[Any] = models.ForeignKey(
        "auth.User",
        on_delete=models.PROTECT,
        related_name="updated_patient_examination_reports",
        null=True,
        blank=True,
    )
    finalized_by: models.ForeignKey[Any] = models.ForeignKey(
        "auth.User",
        on_delete=models.PROTECT,
        related_name="finalized_patient_examination_reports",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["-updated_at", "-id"]
        indexes = [
            models.Index(fields=["patient_examination", "status"]),
            models.Index(fields=["template_name", "status"]),
            models.Index(fields=["updated_at"]),
        ]

    def __str__(self) -> str:
        report_id = getattr(self, "id", None)
        examination_id = getattr(self, "patient_examination_id", None)
        return (
            f"Report<{report_id}> exam={examination_id} "
            f"template={self.template_name} status={self.status} v{self.version}"
        )

    def _clean_author_and_record(self, errors: dict[str, str]) -> None:
        try:
            self.author_academic_titles = validated_annotation_academic_titles(
                self.author_academic_titles
            )
        except ValueError:
            errors["author_academic_titles"] = "Invalid author academic titles."
        if (
            self.author_profession
            and self.author_profession not in AnnotationProfession
        ):
            errors["author_profession"] = "Invalid author profession."
        if self.dtypes_record is not None:
            try:
                self.dtypes_record = validate_dtypes_p_examination_payload(
                    self.dtypes_record
                )
            except ValueError as exc:
                errors["dtypes_record"] = str(exc)

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        self._clean_author_and_record(errors)
        if not str(self.template_name).strip():
            errors["template_name"] = "template_name must not be blank"
        if self.status not in self.Status.values:
            errors["status"] = "status must be draft or final"
        if self.language not in self.Language.values:
            errors["language"] = "language must be de or en"
        if bool(self.knowledge_base_module) != bool(self.knowledge_base_version):
            errors["knowledge_base_module"] = (
                "knowledge_base_module and knowledge_base_version must be set together"
            )
        if (
            not isinstance(self.version, int)
            or isinstance(self.version, bool)
            or self.version < 1
        ):
            errors["version"] = "version must be a positive integer"
        for field_name in (
            "patient_context_snapshot",
            "history_context_snapshot",
        ):
            try:
                value = validate_persisted_report_json_object(
                    getattr(self, field_name),
                    field_name=field_name,
                )
            except ValueError as exc:
                errors[field_name] = str(exc)
            else:
                setattr(self, field_name, value)
        try:
            self.runtime_validation_snapshot = validate_report_runtime_snapshot(
                self.runtime_validation_snapshot
            )
            if (
                self.runtime_validation_snapshot
                and self.runtime_validation_snapshot["template_name"]
                != self.template_name
            ):
                errors["runtime_validation_snapshot"] = (
                    "Runtime validation template must match the report template"
                )
        except ValueError as exc:
            errors["runtime_validation_snapshot"] = str(exc)
        try:
            self.editor_payload = validate_report_editor_payload(self.editor_payload)
        except ValueError as exc:
            errors["editor_payload"] = str(exc)
        else:
            editor_language = self.editor_payload.get("report_language")
            if editor_language is not None and editor_language != self.language:
                errors["editor_payload"] = (
                    "editor_payload report_language must match report language"
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args: object, **kwargs: Unpack[DjangoModelSaveKwargs]) -> None:
        self.clean()
        super().save(*args, **kwargs)

    def mark_final(self, *, user: "User | None" = None) -> None:
        object.__setattr__(self, "status", self.Status.FINAL.value)
        object.__setattr__(self, "finalized_at", timezone.now())
        object.__setattr__(self, "finalized_by", user)
