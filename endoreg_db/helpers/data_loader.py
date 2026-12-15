"""Management-command wrappers exposed through data_load_orchestrator."""

from pathlib import Path

from django.core.management import call_command
from lx_dtypes.models.contracts.knowledge_base import KnowledgeBaseIdentity

ASSET_DIR = Path(__file__).resolve().parent.parent / "assets"


def load_default_ai_model(
    *,
    model_path: Path = ASSET_DIR / "colo_segmentation_RegNetX800MF_6.safetensors",
    bump_version: bool = False,
) -> None:
    """Register a checkpoint, requesting a new version only when explicitly selected."""
    flags = ["--bump_version"] if bump_version else []
    call_command(
        "create_multilabel_model_meta", "--model_path", model_path.as_posix(), *flags
    )


def load_qualification_data():
    """
    Loads qualification data into the database using the corresponding Django management command.
    """
    call_command(
        "load_qualification_data",
    )


def load_shift_data():
    """
    Loads shift data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_shift_data",
    )


def load_base_db_data():
    """
    Loads the base database data by invoking the corresponding Django management command.
    """
    call_command(
        "load_base_db_data",
    )


def load_information_source():
    """
    Loads information source data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_information_source",
    )


def load_risk_data():
    """
    Loads risk data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_risk_data",
    )


def load_center_data():
    """
    Loads center data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_center_data",
    )


def load_endoscope_data():
    """
    Loads endoscope data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_endoscope_data",
    )


def load_distribution_data():
    """
    Loads distribution data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_distribution_data",
    )


def load_gender_data():
    """
    Loads gender data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_gender_data",
    )


def load_report_reader_flag_data():
    """
    Loads the report reader flag data into the database using the corresponding management command.
    """
    call_command(
        "load_report_reader_flag_data",
    )


def load_pdf_type_data():
    """
    Loads report type data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_pdf_type_data",
    )


def load_unit_data():
    """
    Loads unit data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_unit_data",
    )


def load_disease_data():
    """
    Loads disease data into the database using the corresponding Django management command.
    """
    call_command(
        "load_disease_data",
    )


def load_event_data():
    """
    Loads event data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_event_data",
    )


def load_organ_data():
    """
    Loads organ data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_organ_data",
    )


def load_contraindication_data():
    """
    Loads contraindication data into the database using the corresponding management command.
    """
    call_command(
        "load_contraindication_data",
    )


def _load_clinical_data(command: str, package: KnowledgeBaseIdentity | None) -> None:
    """Load the explicitly selected terminology; missing identity fails at the command boundary."""
    options = (
        {
            "module": package.knowledge_base_module,
            "module_version": package.knowledge_base_version,
        }
        if package is not None
        else {}
    )
    call_command(command, **options)


def load_examination_data(package: KnowledgeBaseIdentity | None = None) -> None:
    _load_clinical_data("load_examination_data", package)


def load_lab_value_data():
    """
    Loads laboratory value data into the database using the corresponding Django management command.
    """
    call_command(
        "load_lab_value_data",
    )


def load_finding_data(package: KnowledgeBaseIdentity | None = None) -> None:
    _load_clinical_data("load_finding_data", package)


def load_examination_indication_data(
    package: KnowledgeBaseIdentity | None = None,
) -> None:
    _load_clinical_data("load_examination_indication_data", package)


def load_medication_data():
    """
    Loads medication data into the database using the corresponding Django management command.
    """
    call_command(
        "load_medication_data",
    )


def load_ai_model_label_data():
    """
    Loads AI model label data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_ai_model_label_data",
    )


def load_ai_model_data():
    """
    Loads AI model data into the database by invoking the corresponding Django management command.
    """
    call_command(
        "load_ai_model_data",
    )


def load_green_endoscopy_wuerzburg_data():
    """
    Loads the Green Endoscopy Wuerzburg dataset into the database using the corresponding Django management command.
    """
    call_command(
        "load_green_endoscopy_wuerzburg_data",
    )


def load_data() -> None:
    """Load current application data; clinical terminology is selected separately."""
    load_base_db_data()
    load_green_endoscopy_wuerzburg_data()
