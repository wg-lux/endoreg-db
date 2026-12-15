"""
Serializers für Anonymisierungs-Validierung mit deutschem Datumsformat.

Unterstützt DD.MM.YYYY als Primärformat und YYYY-MM-DD als Fallback.
"""

from __future__ import annotations

from lx_dtypes.models.contracts.study_vocabulary import StudyVocabulary
from rest_framework import serializers

from endoreg_db.models.metadata.sensitive_meta_logic import parse_any_date
from endoreg_db.models.other.tag import Tag
from endoreg_db.services.reports.materialization import DOCUMENT_TYPE_VALUES


class SensitiveMetaValidateSerializer(serializers.Serializer[dict[str, object]]):
    """
    Serializer für SensitiveMeta-Validierung mit deutscher Datums-Priorität.

    Akzeptiert Datumsfelder in folgenden Formaten:
    1. DD.MM.YYYY (bevorzugt) - deutsches Format
    2. YYYY-MM-DD (Fallback) - ISO-Format

    Alle Datumsfelder werden in date-Objekte konvertiert.
    """

    patient_first_name = serializers.CharField(required=True, allow_blank=True)
    patient_last_name = serializers.CharField(required=True, allow_blank=True)
    patient_dob = serializers.CharField(required=True, allow_blank=True)
    examination_date = serializers.CharField(required=True, allow_blank=True)
    casenumber = serializers.CharField(required=True, allow_blank=True)
    anonymized_text = serializers.CharField(required=False, allow_blank=True)
    patient_gender = serializers.CharField(required=False, allow_blank=True)
    center_name = serializers.CharField(required=False, allow_blank=True)
    is_verified = serializers.BooleanField(required=False, default=True)
    file_type = serializers.ChoiceField(
        choices=["video", "pdf"], required=False
    )  # Optional: "video" oder "pdf"
    document_type = serializers.ChoiceField(
        choices=DOCUMENT_TYPE_VALUES,
        required=False,
    )
    external_id = serializers.CharField(required=False, allow_blank=True)
    external_id_origin = serializers.CharField(required=False, allow_blank=True)
    tags = serializers.ListField(
        child=serializers.CharField(allow_blank=False, max_length=Tag.NAME_MAX_LENGTH),
        required=False,
        allow_empty=True,
    )
    validation_comment = serializers.CharField(required=False, allow_blank=True)
    no_more_names_confirmed = serializers.BooleanField(required=False, allow_null=True)

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        vocabulary = self.context.get("vocabulary")
        if not isinstance(vocabulary, StudyVocabulary):
            from endoreg_db.services.studies.vocabulary import host_study_vocabulary

            vocabulary = host_study_vocabulary()
        confirmation = attrs.get("no_more_names_confirmed")
        if isinstance(confirmation, bool) and not vocabulary.resolve(
            "name_confirmation", "confirmed" if confirmation else "not_confirmed"
        ):
            raise serializers.ValidationError(
                {"no_more_names_confirmed": "Unsupported study choice."}
            )
        for field, group in (
            ("document_type", "document_type"),
            ("file_type", "media_type"),
            ("patient_gender", "gender"),
        ):
            value = attrs.get(field)
            if not isinstance(value, str) or not value:
                continue
            canonical = vocabulary.resolve(group, value)
            if canonical is None:
                raise serializers.ValidationError({field: "Unsupported study choice."})
            attrs[field] = canonical
        return attrs

    def validate_patient_dob(self, value: str):
        """
        Validiert patient_dob mit deutscher Format-Priorität.

        Akzeptierte Formate:
        - DD.MM.YYYY (z.B. "21.03.1994")
        - YYYY-MM-DD (z.B. "1994-03-21")
        """

        if value == "" or not value:
            raise serializers.ValidationError(
                "Ungültiges Datum. Kein Input! Erlaubte Formate: DD.MM.YYYY oder YYYY-MM-DD."
            )

        parsed_date = parse_any_date(value)
        if not parsed_date:
            raise serializers.ValidationError(
                "Ungültiges Datum. Erlaubte Formate: DD.MM.YYYY oder YYYY-MM-DD."
            )
        return parsed_date

    def validate_examination_date(self, value: str):
        """
        Validiert examination_date mit deutscher Format-Priorität.

        Akzeptierte Formate:
        - DD.MM.YYYY (z.B. "15.02.2024")
        - YYYY-MM-DD (z.B. "2024-02-15")
        """
        if value == "" or not value:
            raise serializers.ValidationError(
                "Ungültiges Datum. Kein Input! Erlaubte Formate: DD.MM.YYYY oder YYYY-MM-DD."
            )

        parsed_date = parse_any_date(value)
        if not parsed_date:
            raise serializers.ValidationError(
                "Ungültiges Datum. Erlaubte Formate: DD.MM.YYYY oder YYYY-MM-DD."
            )
        return parsed_date
