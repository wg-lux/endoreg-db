"""Test fixtures share command dispatch with the application orchestrator."""

from pathlib import Path

from endoreg_db.config.settings import dataloader
from endoreg_db.helpers import data_load_orchestrator as loader
from endoreg_db.models.label.label import Label
from endoreg_db.models.label.label_set import LabelSet
from endoreg_db.models.label.label_type import LabelType

ASSET_DIR = Path(__file__).resolve().parent.parent / "assets"

load_qualification_data = loader.load_qualification_data
load_shift_data = loader.load_shift_data
load_base_db_data = loader.load_base_db_data
load_information_source_data = loader.load_information_source
load_risk_data = loader.load_risk_data
load_center_data = loader.load_center_data
load_endoscope_data = loader.load_endoscope_data
load_distribution_data = loader.load_distribution_data
load_gender_data = loader.load_gender_data
load_report_reader_flag_data = loader.load_report_reader_flag_data
load_pdf_type_data = loader.load_pdf_type_data
load_unit_data = loader.load_unit_data
load_disease_data = loader.load_disease_data
load_event_data = loader.load_event_data
load_organ_data = loader.load_organ_data
load_contraindication_data = loader.load_contraindication_data
load_lab_value_data = loader.load_lab_value_data
load_medication_data = loader.load_medication_data
load_green_endoscopy_wuerzburg_data = loader.load_green_endoscopy_wuerzburg_data


def load_default_ai_model() -> None:
    loader.load_default_ai_model(
        model_path=ASSET_DIR / "colo_segmentation_RegNetX800MF_6.safetensors",
        bump_version=True,
    )


def load_examination_data() -> None:
    loader.load_examination_data(dataloader.CLINICAL_PACKAGE)


def load_finding_data() -> None:
    loader.load_finding_data(dataloader.CLINICAL_PACKAGE)


def load_examination_indication_data() -> None:
    loader.load_examination_indication_data(dataloader.CLINICAL_PACKAGE)


def load_ai_model_label_data() -> None:
    if (
        LabelType.objects.exists()
        and Label.objects.exists()
        and LabelSet.objects.exists()
    ):
        return
    loader.load_ai_model_label_data()


def load_ai_model_data() -> None:
    load_ai_model_label_data()
    loader.load_ai_model_data()


def load_data() -> None:
    """Load fixture dependencies in order, including the selected clinical graph."""

    load_information_source_data()
    load_risk_data()
    load_center_data()
    load_endoscope_data()
    load_distribution_data()

    load_gender_data()
    load_report_reader_flag_data()
    load_pdf_type_data()
    load_unit_data()
    load_disease_data()
    load_event_data()
    load_organ_data()
    load_contraindication_data()
    load_finding_data()
    load_examination_indication_data()
    load_examination_data()
    load_lab_value_data()
    load_medication_data()

    load_ai_model_label_data()
    load_ai_model_data()

    load_green_endoscopy_wuerzburg_data()
