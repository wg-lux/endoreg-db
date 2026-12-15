//! Clinical privacy, annotation and release workflow decisions; mirrors endoreg_db/services/clinical_lifecycle.

use pyo3::prelude::*;

pub(crate) mod classification_choice;
pub(crate) mod verification_input;
pub(crate) mod workflow;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        classification_choice::inspect_classification_choice,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        classification_choice::project_classification_choice,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        verification_input::normalize_sensitive_meta_verification_flag,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        verification_input::has_sensitive_meta_verification_update,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        workflow::classify_video_revalidation_identity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow::clinical_workflow_tables,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow::reduce_clinical_workflow,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow::clinical_evidence_rejection,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow::project_clinical_workflow,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow::clinical_workflow_allowed_events,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        workflow::clinical_workflow_stage_totals,
        module
    )?)?;
    Ok(())
}
