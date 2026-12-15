//! Import processing stack and anonymization status derivation; mirrors endoreg_db/services/imports.

use pyo3::prelude::*;

pub(crate) mod anonymization_status;
pub(crate) mod attempt_policy;
pub(crate) mod processing_stack;
pub(crate) mod study_cohort;
pub(crate) mod study_exchange_migration;
pub(crate) mod study_prefill;
pub(crate) mod study_projection;
pub(crate) mod study_reference;
pub(crate) mod study_revision_export;
pub(crate) mod table_blocks;
pub(crate) mod tabular;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        anonymization_status::import_checkpoint_pending,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        anonymization_status::anonymization_status_rules,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        anonymization_status::derive_anonymization_status,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        anonymization_status::derive_report_anonymization_status,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        anonymization_status::anonymization_status_phase,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        attempt_policy::plan_report_import_attempt,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        attempt_policy::plan_video_import_attempt,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        processing_stack::new_import_processing_stack,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        processing_stack::transition_import_processing_stack,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        study_cohort::validate_study_cohort_filters,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        study_cohort::project_study_cohort_cases,
        module
    )?)?;

    module.add_class::<study_exchange_migration::StudyReleaseProjection>()?;

    module.add_function(wrap_pyfunction!(
        study_prefill::rank_study_prefill_headers,
        module
    )?)?;

    module.add_class::<study_projection::StudyRowProjection>()?;

    module.add_function(wrap_pyfunction!(
        study_reference::study_vocabulary_term_order,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        study_reference::study_preset_identity_collision,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        study_revision_export::study_revision_leaves,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        study_revision_export::study_workbook_text_is_lossless,
        module
    )?)?;

    module.add_class::<table_blocks::TableDocument>()?;
    module.add_class::<table_blocks::RowStream>()?;

    module.add_function(wrap_pyfunction!(tabular::rank_tabular_templates, module)?)?;
    module.add_function(wrap_pyfunction!(tabular::project_tabular_row, module)?)?;
    module.add_function(wrap_pyfunction!(
        tabular::normalize_tabular_patient_gender,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        tabular::project_preanonymized_tabular_payload,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        processing_stack::admit_import_checkpoint,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        processing_stack::report_dispatch_outcome,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        anonymization_status::admit_video_anonymization,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        study_exchange_migration::study_package_action,
        module
    )?)?;
    Ok(())
}
